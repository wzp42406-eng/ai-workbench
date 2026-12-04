"""Sync must be idempotent and never overwrite private follow-up fields."""
import copy
import unittest
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from datetime import datetime
from zoneinfo import ZoneInfo
from test_prospects import company, NOW
from prospects import merge_report
try:
    from feishu_sync import build_rows, plan_writes, LarkClient, single_writer
except ImportError:
    build_rows=plan_writes=None

class FeishuSyncTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(callable(build_rows),'Feishu sync mapping is not implemented')
        self.private=tempfile.TemporaryDirectory();self.addCleanup(self.private.cleanup)
        self.report=merge_report({}, {'companies':[company()], 'queries':['跨境电商 营收']},NOW)
    def test_master_key_stable_and_private_fields_never_written(self):
        rows=build_rows(self.report)['companies'];row=rows[0]
        self.assertEqual(row['唯一键'],self.report['companies'][0]['id'])
        for field in ('跟进状态','负责人','跟进备注','下次跟进时间'):
            self.assertNotIn(field,row)
        renamed=copy.deepcopy(self.report);renamed['companies'][0]['name']='已核实的新法人名'
        self.assertEqual(build_rows(renamed)['companies'][0]['唯一键'],row['唯一键'])
    def test_same_day_retry_does_not_create_duplicates(self):
        rows=build_rows(self.report)['companies'];row=rows[0]
        existing={row['唯一键']:{'record_id':'rec_one','hash':row['采集内容指纹']}}
        creates,updates=plan_writes(existing,rows)
        self.assertEqual((creates,updates),([],{}))
        changed=copy.deepcopy(rows);changed[0]['采集内容指纹']='changed';changed[0]['业务']='新增渠道'
        creates,updates=plan_writes(existing,changed)
        self.assertEqual(creates,[]);self.assertEqual(updates['rec_one']['业务'],'新增渠道')
        self.assertNotIn('跟进备注',updates['rec_one'])
    def test_snapshots_key_by_day_and_company(self):
        first=build_rows(self.report)['snapshots'][0]
        again=build_rows(self.report)['snapshots'][0]
        self.assertEqual(first['唯一键'],again['唯一键'])
        next_report=copy.deepcopy(self.report);next_report['date']='2026-12-05';next_report['companies'][0]['last_seen']='2026-12-05'
        second=build_rows(next_report)['snapshots'][0]
        self.assertNotEqual(first['唯一键'],second['唯一键'])
    def test_missing_revenue_does_not_turn_into_zero(self):
        self.report['companies'][0]['revenue']['amount_cny']=None
        row=build_rows(self.report)['companies'][0]
        self.assertIsNone(row['营收金额（亿元）'])
    def test_unseen_old_companies_do_not_get_new_daily_snapshot(self):
        self.report['companies'][0]['last_seen']='2026-12-03'
        self.assertEqual(build_rows(self.report)['snapshots'],[])
    def test_failed_run_uses_attempt_date_and_does_not_duplicate_old_snapshot(self):
        self.report['run']={'status':'failed','attempted_at':'2026-12-05T08:30:00+08:00','errors':['检索失败']}
        rows=build_rows(self.report)
        self.assertEqual(rows['snapshots'],[])
        self.assertEqual(rows['runs'][0]['唯一键'],'run:2026-12-05')
        self.assertEqual(rows['runs'][0]['采集状态'],['失败'])
    def test_duplicate_incoming_keys_are_rejected(self):
        row=build_rows(self.report)['companies'][0]
        with self.assertRaises(ValueError):plan_writes({},[row,row])

    def test_index_reads_all_pages_from_manifest(self):
        class Pages(LarkClient):
            def call(self,command,table_id=None,extra=None,payload=None):
                offset=int(extra[extra.index('--offset')+1]);name=extra[extra.index('--output')+1]
                first=offset==0;row={'record_id':'rec_a' if first else 'rec_b','唯一键':'co-a' if first else 'co-b','采集内容指纹':'hash'}
                (self.cwd/name).write_text(json.dumps(row)+'\n')
                (self.cwd/name).with_suffix('.manifest.json').write_text(json.dumps({'has_more':first,'next_offset':1 if first else None,'rev':7}))
                return {},{'ok':True,'data':{}}
        with tempfile.TemporaryDirectory() as folder:
            result=Pages({'base_token':'base'},folder).index('tbltest')
        self.assertEqual(set(result),{'co-a','co-b'})
        self.assertEqual(result['co-b']['record_id'],'rec_b')
    def test_retry_after_ambiguous_create_does_not_duplicate(self):
        row=build_rows(self.report)['companies'][0]
        class Remote(LarkClient):
            def __init__(self,folder):
                super().__init__({'base_token':'base'},folder);self.records={};self.fail=True
            def index(self,table):return {v['唯一键']:{'record_id':k,'hash':v['采集内容指纹']} for k,v in self.records.items()}
            def call(self,command,table_id=None,extra=None,payload=None):
                if command=='+record-batch-create':
                    for item in payload['create_records']:self.records['rec'+str(len(self.records))]=copy.deepcopy(item)
                    if self.fail:self.fail=False;raise TimeoutError('response lost after committed write')
                elif command=='+record-batch-update':self.records.update(copy.deepcopy(payload['update_records']))
                return {},{'ok':True}
        remote=Remote(self.private.name)
        with self.assertRaises(TimeoutError):remote.sync('table',[row])
        result=remote.sync('table',[row])
        self.assertEqual(len(remote.records),1)
        self.assertEqual(result,{'created':0,'updated':0,'unchanged':1})

    def test_only_one_sync_process_can_write(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'sync.lock'
            with single_writer(path):
                with self.assertRaises(RuntimeError):
                    with single_writer(path):pass
            with single_writer(path):pass

    def test_ndjson_success_manifest_is_not_treated_as_api_error(self):
        body={'manifest_version':'v1','format':'ndjson','base_token':'base','table_id':'tblone','records_count':0,'has_more':False}
        with tempfile.TemporaryDirectory() as folder:
            client=LarkClient({'base_token':'base'},folder)
            with patch('feishu_sync.subprocess.run',return_value=SimpleNamespace(returncode=0,stdout=json.dumps(body),stderr='')):
                data,_=client.call('+record-list','tblone',extra=['--format','ndjson'])
        self.assertFalse(data['has_more'])
    def test_foreign_ndjson_manifest_is_rejected(self):
        body={'manifest_version':'v1','format':'ndjson','base_token':'other','table_id':'tblone','records_count':0,'has_more':False}
        with tempfile.TemporaryDirectory() as folder:
            client=LarkClient({'base_token':'base'},folder)
            with patch('feishu_sync.subprocess.run',return_value=SimpleNamespace(returncode=0,stdout=json.dumps(body),stderr='')):
                with self.assertRaises(RuntimeError):client.call('+record-list','tblone',extra=['--format','ndjson'])

    def test_acknowledged_write_waits_for_eventual_read_visibility(self):
        row=build_rows(self.report)['companies'][0]
        class Delayed(LarkClient):
            def __init__(self,folder):
                super().__init__({'base_token':'base'},folder);self.records={};self.reads=0
            def index(self,table):
                self.reads+=1
                if self.reads<3:return {}
                return {v['唯一键']:{'record_id':k,'hash':v['采集内容指纹']} for k,v in self.records.items()}
            def call(self,command,table_id=None,extra=None,payload=None):
                for item in payload['create_records']:self.records['rec_one']=copy.deepcopy(item)
                return {},{'ok':True}
        remote=Delayed(self.private.name)
        with patch('feishu_sync.time.sleep'):
            result=remote.sync('table',[row])
        self.assertEqual(result['created'],1)
        self.assertEqual(len(remote.records),1)

    def test_gmv_is_not_written_as_revenue_amount(self):
        self.report['companies'][0]['revenue'].update(metric='gmv',amount_cny=800000000)
        self.assertIsNone(build_rows(self.report)['companies'][0]['营收金额（亿元）'])

    def test_restarted_sync_does_not_recreate_acknowledged_but_invisible_rows(self):
        row=build_rows(self.report)['companies'][0];created=[]
        class Stale(LarkClient):
            def index(self,table):return {}
            def call(self,command,table_id=None,extra=None,payload=None):
                created.extend(copy.deepcopy(payload['create_records']))
                return {'record_id_list':['rec_one']},{'ok':True}
        with patch('feishu_sync.time.sleep'):
            with self.assertRaises(RuntimeError):Stale({'base_token':'base'},self.private.name).sync('table',[row])
            with self.assertRaises(RuntimeError):Stale({'base_token':'base'},self.private.name).sync('table',[row])
        self.assertEqual(len(created),1)

if __name__=='__main__':unittest.main()
