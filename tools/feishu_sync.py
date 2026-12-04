#!/usr/bin/env python3
"""One-way sync of public research into a private, user-owned Feishu Base.

Credentials remain in lark-cli's Keychain. Resource IDs live in a private config
outside this public repository. Human follow-up fields are never read or written.
"""
import argparse
from contextlib import contextmanager
import fcntl
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from zoneinfo import ZoneInfo
from prospects import atomic_write

HASH_FIELD='采集内容指纹'
KEY_FIELD='唯一键'
HUMAN_FIELDS={'跟进状态','负责人','跟进备注','下次跟进时间'}
STATUS={'eligible':'可拓客','review':'待核验','excluded':'已排除'}
MATCH={'high':'高匹配','medium':'较匹配','low':'待补充'}
REVENUE={'preferred':'1亿—20亿优先','secondary':'超过20亿—50亿次优先','small':'低于1亿补充','unknown':'营收待核验','over_limit':'超过50亿排除'}

@contextmanager
def single_writer(path):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('a+') as handle:
        path.chmod(0o600)
        try:fcntl.flock(handle.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise RuntimeError('另一次飞书同步仍在运行，本轮停止以避免重复创建')
        try:yield
        finally:fcntl.flock(handle.fileno(),fcntl.LOCK_UN)

def with_hash(fields):
    payload=json.dumps(fields,ensure_ascii=False,sort_keys=True,separators=(',',':'))
    return {**fields,HASH_FIELD:hashlib.sha256(payload.encode()).hexdigest()}

def company_fields(c,position):
    r=c.get('revenue',{});fit=c.get('fit',{});rank=c.get('ranking',{})
    amount=r.get('amount_cny')
    return {KEY_FIELD:c['id'],'企业名称':c['name'],'品牌':'、'.join(c.get('brands',[])),
        '行业':[c['sector']],'地区':c.get('city',''),'业务':c.get('business',''),'规模线索':c.get('scale',''),
        '渠道':'、'.join(c.get('channels',[])),'拓客资格':[STATUS[c['qualification']['status']]],
        '筛选依据':'；'.join(c['qualification']['reasons']),
        '营收金额（亿元）':amount/100000000 if r.get('metric')=='revenue' and isinstance(amount,(int,float)) and not isinstance(amount,bool) else None,
        '营收年度':str(r.get('period') or ''),'营收口径':{'revenue':'营业收入','sales':'销售额','gmv':'GMV','unknown':'未知'}.get(r.get('metric'),'未知'),
        '营收证据':r.get('evidence',''),'上市核验':c.get('listing',{}).get('evidence',''),
        '营收层级':[REVENUE[rank.get('revenue_tier','unknown')]],
        '画像匹配':[MATCH[rank.get('match_level','low')]],'高匹配优先':bool(rank.get('highlight')),
        '匹配依据':'；'.join(rank.get('reasons',[])),'需留意':'；'.join(rank.get('cautions',[])),
        '数据痛点（假设）':'；'.join(fit.get('pain_hypotheses',[])),
        '验证问题':fit.get('validation_question',''),'开场参考':fit.get('opener',''),
        '公开触达入口':'\n'.join(x['label']+'：'+x['url'] for x in c.get('contacts',[])),
        '来源':'\n'.join(x['title']+'：'+x['url'] for x in c.get('sources',[])),
        '首次发现':c['first_seen'],'最近发现':c['last_seen'],'最近核验':c['last_verified'],'推荐顺序':position}

def build_rows(report):
    companies=[];snapshots=[];run=report.get('run',{})
    for i,c in enumerate(report.get('companies',[]),1):
        fields=company_fields(c,i);companies.append(with_hash(fields))
        if run.get('status')!='failed' and c.get('last_seen')==report.get('date'):
            snapshot={**fields,KEY_FIELD:f"{report['date']}:{c['id']}",'企业ID':c['id'],'发现日期':report['date']}
            snapshots.append(with_hash(snapshot))
    attempted=run.get('attempted_at') or report.get('generated_at')
    if not attempted:
        raise ValueError('缺少采集执行时间，不能伪造飞书采集日志')
    run_date=datetime.fromisoformat(attempted.replace('Z','+00:00')).astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat()
    counts={k:sum(c['qualification']['status']==k for c in report.get('companies',[])) for k in STATUS}
    entry={KEY_FIELD:'run:'+run_date,'采集日期':run_date,'采集状态':[{'success':'成功','partial':'部分完成','failed':'失败'}.get(run.get('status'),'部分完成')],
        '执行时间':attempted,'最近有结果日期':report.get('date',''),'新增家数':run.get('new_count',0),'复核家数':run.get('updated_count',0),
        '可拓客家数':counts['eligible'],'待核验家数':counts['review'],'已排除家数':counts['excluded'],
        '检索次数':run.get('query_count',0),'来源数量':run.get('source_count',0),
        '检索范围':'\n'.join(run.get('queries',[])),'未完成项':'；'.join(run.get('errors',[])),'本轮说明':run.get('summary','')}
    return {'companies':companies,'snapshots':snapshots,'runs':[with_hash(entry)]}

def plan_writes(existing,rows):
    creates=[];updates={};seen=set()
    for row in rows:
        key=row.get(KEY_FIELD)
        if not isinstance(key,str) or not key or key in seen:
            raise ValueError('待同步行缺少唯一键或出现重复')
        if HUMAN_FIELDS & row.keys():
            raise ValueError('自动采集不得写人工跟进字段')
        seen.add(key);old=existing.get(key)
        if old is None:creates.append(row)
        elif old['hash']!=row[HASH_FIELD]:updates[old['record_id']]=row
    return creates,updates

class LarkClient:
    def __init__(self,config,private_dir):
        self.config=config;self.cwd=Path(private_dir).resolve();self.cwd.mkdir(parents=True,exist_ok=True)
        self.cwd.chmod(0o700)
    def call(self,command,table_id=None,extra=None,payload=None):
        args=['lark-cli','base',command,'--as','user','--base-token',self.config['base_token']]
        if table_id:args+=['--table-id',table_id]
        args+=extra or []
        path=None
        if payload is not None:
            with tempfile.NamedTemporaryFile('w',suffix='.json',prefix='payload-',dir=self.cwd,delete=False,encoding='utf-8') as f:
                json.dump(payload,f,ensure_ascii=False);path=Path(f.name)
            args+=['--json','@'+path.name]
        env={**os.environ,'LARKSUITE_CLI_NO_UPDATE_NOTIFIER':'1','LARKSUITE_CLI_NO_SKILLS_NOTIFIER':'1'}
        try:
            response=subprocess.run(args,cwd=self.cwd,env=env,capture_output=True,text=True,timeout=60)
        finally:
            if path:path.unlink(missing_ok=True)
        try:body=json.loads(response.stdout if response.returncode==0 else response.stderr)
        except json.JSONDecodeError:raise RuntimeError('飞书CLI未返回可识别结果；停止同步，保留现有记录')
        is_manifest=(command=='+record-list' and '--format' in args and args[args.index('--format')+1]=='ndjson'
            and body.get('manifest_version')=='v1' and body.get('format')=='ndjson'
            and body.get('base_token')==self.config['base_token'] and body.get('table_id')==table_id
            and isinstance(body.get('records_count'),int) and isinstance(body.get('has_more'),bool))
        if response.returncode==0 and is_manifest:return body,body
        if response.returncode or body.get('ok') is not True:
            error=body.get('error',{});raise RuntimeError('飞书同步失败：'+str(error.get('message','权限或连接异常')))
        return body.get('data',body),body
    def index(self,table_id):
        index={};offset=0;first_rev=None
        while True:
            name=f'keys-{table_id}-{offset}.ndjson'
            data,envelope=self.call('+record-list',table_id,extra=['--field-id',KEY_FIELD,'--field-id',HASH_FIELD,'--limit','2000','--offset',str(offset),'--format','ndjson','--output',name,'--overwrite'])
            path=self.cwd/name
            if not path.exists():raise RuntimeError('飞书未输出唯一键索引，停止写入')
            rows=[json.loads(x) for x in path.read_text().splitlines() if x.strip()]
            for row in rows:
                fields=row.get('fields',row);key=fields.get(KEY_FIELD)
                if not key:continue  # User-created rows without sync keys are not managed.
                rid=row.get('record_id') or row.get('id')
                if not isinstance(key,str) or not rid:raise RuntimeError('飞书唯一键记录格式异常')
                if key in index:raise RuntimeError('飞书存在重复唯一键，停止自动写入，需先核对')
                index[key]={'record_id':rid,'hash':fields.get(HASH_FIELD,'')}
            manifest_path=path.with_suffix('.manifest.json')
            if not manifest_path.exists():raise RuntimeError('缺少飞书分页manifest，停止写入')
            manifest=json.loads(manifest_path.read_text())
            more=manifest.get('has_more')
            if not isinstance(more,bool):raise RuntimeError('无法确认飞书分页是否完整，停止写入')
            revision=manifest.get('rev')
            if offset==0:first_rev=revision
            elif first_rev is None or revision!=first_rev:raise RuntimeError('飞书分页期间数据发生变化，停止写入以避免重复或遗漏')
            if not more:return index
            next_offset=manifest.get('next_offset')
            if not isinstance(next_offset,int) or next_offset<=offset:raise RuntimeError('飞书分页游标无效')
            offset=next_offset
    def pending_path(self,table_id):
        return self.cwd/('pending-'+hashlib.sha256(table_id.encode()).hexdigest()[:16]+'.json')
    def read_pending(self,table_id):
        path=self.pending_path(table_id)
        pending=json.loads(path.read_text()) if path.exists() else {}
        if not isinstance(pending,dict) or not all(isinstance(k,str) and isinstance(v,dict) for k,v in pending.items()):
            raise RuntimeError('飞书待确认写入日志异常，停止同步')
        return pending
    def save_pending(self,table_id,pending):
        atomic_write(self.pending_path(table_id),pending)
    def reconcile_pending(self,table_id,existing):
        pending=self.read_pending(table_id)
        if not pending:return existing
        for attempt in range(5):
            if all(key in existing for key in pending):
                self.save_pending(table_id,{})
                return existing
            if attempt==4:raise RuntimeError('上次新增结果仍未可读；已保留待确认日志，禁止重新创建以避免重复行')
            time.sleep(2);existing=self.index(table_id)
    def sync(self,table_id,rows):
        existing=self.reconcile_pending(table_id,self.index(table_id));creates,updates=plan_writes(existing,rows)
        for start in range(0,len(creates),200):
            batch=creates[start:start+200];pending=self.read_pending(table_id)
            for row in batch:
                pending[row[KEY_FIELD]]={'hash':row[HASH_FIELD],'acknowledged':False,'record_id':None}
            self.save_pending(table_id,pending)  # Write ahead of the external side effect.
            data,_=self.call('+record-batch-create',table_id,payload={'create_records':batch})
            ids=data.get('record_id_list',[])
            for i,row in enumerate(batch):
                pending[row[KEY_FIELD]]['acknowledged']=True
                if len(ids)==len(batch) and isinstance(ids[i],str):pending[row[KEY_FIELD]]['record_id']=ids[i]
            self.save_pending(table_id,pending)
            if data.get('ignored_fields'):raise RuntimeError('飞书忽略了部分字段，需要核对表结构')
        items=list(updates.items())
        for start in range(0,len(items),200):
            data,_=self.call('+record-batch-update',table_id,payload={'update_records':dict(items[start:start+200])})
            if data.get('ignored_fields'):raise RuntimeError('飞书忽略了部分更新字段，需要核对表结构')
        # Base acknowledges writes before the read index catches up. Poll only
        # the read side; never repeat an acknowledged create to chase visibility.
        for attempt in range(5):
            verified=self.index(table_id)
            if all(verified.get(row[KEY_FIELD],{}).get('hash')==row[HASH_FIELD] for row in rows):break
            if attempt==4:raise RuntimeError('飞书写入已响应，但读取结果尚未核对一致；停止并保留现有记录')
            time.sleep(2)
        pending=self.read_pending(table_id)
        self.save_pending(table_id,{key:value for key,value in pending.items() if key not in verified})
        return {'created':len(creates),'updated':len(updates),'unchanged':len(rows)-len(creates)-len(updates)}

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--report',default='prospects.json');p.add_argument('--config',required=True);p.add_argument('--dry-run',action='store_true');args=p.parse_args()
    report=json.loads(Path(args.report).read_text());rows=build_rows(report)
    if args.dry_run:
        print(json.dumps({'tables':{k:len(v) for k,v in rows.items()},'human_fields_written':False},ensure_ascii=False));return
    config_path=Path(args.config).resolve();config=json.loads(config_path.read_text())
    if config.get('identity')!='user':raise ValueError('必须使用用户身份，禁止回退为应用身份')
    with single_writer(config_path.parent/'sync.lock'):
        client=LarkClient(config,config_path.parent/'sync-work')
        results={key:client.sync(config['tables'][key],value) for key,value in rows.items()}
    print(json.dumps({'ok':True,'tables':results,'url':config['url']},ensure_ascii=False))

if __name__=='__main__':main()
