#!/usr/bin/env python3
"""Validate public prospect research, qualify conservatively and merge by entity.

Research is supplied as JSON by the daily browsing agent; this module never invents
company facts. Follow-up notes stay exclusively in the browser.
"""
import argparse
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
from datetime import datetime, date
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

LIMIT = 5_000_000_000
PREFERRED_MIN = 100_000_000
PREFERRED_MAX = 2_000_000_000
SIGNAL_WEIGHTS = {"data_complexity":2, "analysis_need":3, "operating_change":1, "team_fit":1, "region_fit":1}
CAUTIONS = {"ipo", "large_team", "system_fit", "source_gap"}
OLD_REVENUE_REASON = "公开营业收入超过30亿元"
SECTORS = {'电商', '跨境电商', '零售', '连锁'}

def normalize(value):
    return re.sub(r'[\s·•（）()，,。.]', '', value or '').casefold()

def credit_code(value):
    return value.strip().upper() if isinstance(value,str) else None

def public_url(value):
    try:
        u = urlparse(value)
        return u.scheme in ('http', 'https') and bool(u.hostname) and not u.username and not u.password
    except (TypeError, ValueError):
        return False

def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0

def qualify(company, now):
    listing, revenue = company.get('listing', {}), company.get('revenue', {})
    ids = {s['id'] for s in company.get('sources', []) if s.get('id') and public_url(s.get('url')) and s.get('kind') != 'search_only'}
    def has_evidence(item):
        return bool(item.get('evidence') and item.get('source_ids') and set(item['source_ids']).issubset(ids))
    try:
        age = (now.date() - date.fromisoformat(listing.get('as_of', ''))).days
    except (ValueError, TypeError):
        age = None
    recent_listing = age is not None and 0 <= age <= 90
    reliable_revenue = (has_evidence(revenue) and revenue.get('confidence') == 'high'
                        and revenue.get('scope') in ('entity','group')
                        and not revenue.get('conflicting')
                        and str(revenue.get('period')) == str(now.year - 1))
    lower,amount,upper=(revenue.get(k) for k in ('lower_bound_cny','amount_cny','upper_bound_cny'))
    minimum=lower if number(lower) else amount
    invalid_range=(number(lower) and number(upper) and lower>upper) or (number(amount) and number(lower) and amount<lower) or (number(amount) and number(upper) and amount>upper)
    excluded = []
    if listing.get('status') in ('listed', 'listed_parent') and has_evidence(listing) and recent_listing:
        excluded.append('已上市或为上市集团控股主体')
    if reliable_revenue and not invalid_range and revenue.get('metric') == 'revenue' and number(minimum) and minimum > LIMIT:
        excluded.append('公开营业收入超过50亿元')
    if company.get('historical_exclusion'):
        excluded.extend(reason for reason in company['historical_exclusion'] if reason != OLD_REVENUE_REASON)
    if excluded:
        return {'status':'excluded', 'reasons':sorted(set(excluded))}
    reasons = ['营收上下界存在矛盾'] if invalid_range else []
    if listing.get('status') != 'unlisted' or not has_evidence(listing):
        reasons.append('上市状态或主体关系待核验')
    try:
        age = (now.date() - date.fromisoformat(listing.get('as_of', ''))).days
        if age < 0 or age > 90:
            reasons.append('上市核验超过90天或日期异常')
    except (ValueError, TypeError):
        reasons.append('缺少上市核验日期')
    if revenue.get('metric') != 'revenue':
        reasons.append('GMV、销售额不能替代营业收入')
    amount, upper = revenue.get('amount_cny'), revenue.get('upper_bound_cny')
    if not number(amount) and not number(upper):
        reasons.append('缺少可核对的营收上限')
    if number(upper) and upper > LIMIT:
        reasons.append('营收区间跨越50亿元门槛')
    if revenue.get('confidence') != 'high' or revenue.get('scope') not in ('entity', 'group') or not has_evidence(revenue):
        reasons.append('营收证据或统计主体待核验')
    if revenue.get('conflicting'):
        reasons.append('营收证据存在冲突')
    if str(revenue.get('period')) != str(now.year - 1):
        reasons.append('缺少最近完整年度营收')
    return {'status':'review' if reasons else 'eligible', 'reasons':reasons or ['未上市，最近完整年度营收不超过50亿元']}

def rank_company(company, now):
    """Evidence-backed sales priority, not a conversion probability."""
    revenue=company.get('revenue',{})
    ids={s['id'] for s in company.get('sources',[]) if s.get('id') and public_url(s.get('url')) and s.get('kind')!='search_only'}
    def supported(item):
        return bool(item.get('evidence') and item.get('source_ids') and set(item['source_ids']).issubset(ids))
    reliable=(revenue.get('metric')=='revenue' and revenue.get('confidence')=='high'
              and revenue.get('scope') in ('entity','group') and not revenue.get('conflicting')
              and str(revenue.get('period'))==str(now.year-1) and supported(revenue))
    amount, upper=revenue.get('amount_cny'),revenue.get('upper_bound_cny')
    lower=revenue.get('lower_bound_cny')
    lo=lower if number(lower) else amount if number(amount) else None
    hi=upper if number(upper) else amount if number(amount) else None
    tier='unknown'
    if reliable and lo is not None and lo>LIMIT and (hi is None or lo<=hi):
        tier='over_limit'
    elif reliable and lo is not None and hi is not None and lo<=hi:
        if PREFERRED_MIN<=lo<=hi<=PREFERRED_MAX: tier='preferred'
        elif PREFERRED_MAX<lo<=hi<=LIMIT: tier='secondary'
        elif hi<PREFERRED_MIN: tier='small'
        elif lo>LIMIT: tier='over_limit'
    band_labels={'preferred':'1亿—20亿元 · 优先','secondary':'超过20亿—50亿元 · 次优先','small':'低于1亿元 · 补充','unknown':'营收分层待核验','over_limit':'超过50亿元 · 排除'}
    fit=company.get('fit',{})
    signals=[];seen=set()
    for item in fit.get('signals',[]):
        if item.get('dimension') not in seen and supported(item):
            signals.append(item);seen.add(item['dimension'])
    cautions=[x for x in fit.get('cautions',[]) if supported(x)]
    score=(1 if company.get('sector') in SECTORS else 0)+sum(SIGNAL_WEIGHTS.get(x['dimension'],0) for x in signals)
    score=max(0,score-len(cautions)*2)
    # A high match needs a complexity/analysis signal, not region and company size alone.
    high=score>=4 and bool(seen & {'data_complexity','analysis_need'}) and not cautions
    level='high' if high else 'medium' if score>=3 else 'low'
    qualification=qualify(company,now)
    highlight=high and qualification['status']!='excluded' and tier not in ('small','over_limit')
    return {'revenue_tier':tier,'revenue_label':band_labels[tier], 'match_level':level,
            'match_label':{'high':'画像高匹配','medium':'画像较匹配','low':'画像待补充'}[level],
            'match_score':score,'reasons':[x['evidence'] for x in signals],
            'cautions':[x['evidence'] for x in cautions], 'highlight':highlight,
            'highlight_label':('高匹配 · 优先核验' if qualification['status']=='review' else '高匹配 · 优先拓客') if highlight else ''}

def refresh_rankings(report, now):
    """Apply preference changes without pretending to have researched again."""
    result=copy.deepcopy(report)
    for c in result.get('companies',[]):
        c['qualification']=qualify(c,now)
        c['ranking']=rank_company(c,now)
    tier_order={'preferred':0,'secondary':1,'small':2,'unknown':3,'over_limit':4}
    result['companies'].sort(key=lambda c:({'eligible':0,'review':1,'excluded':2}[c['qualification']['status']],
        tier_order[c['ranking']['revenue_tier']],-c['ranking']['match_score'],
        -date.fromisoformat(c['last_seen']).toordinal(),c['name']))
    result['ranking_policy']={'id':'2026-12-04-revenue-1-20-50','updated_at':now.isoformat(timespec='seconds'),
        'preferred_revenue_cny':[PREFERRED_MIN,PREFERRED_MAX],'secondary_max_cny':LIMIT,
        'order':'资格分组 → 营收层级 → 有来源的客户画像匹配度；高匹配标红，未核实资格标优先核验'}
    return result

def validate(company):
    if not isinstance(company, dict) or not isinstance(company.get('name'), str) or not company['name'].strip():
        raise ValueError('企业必须有经营主体名称')
    if company.get('sector') not in SECTORS:
        raise ValueError('行业不在目标范围内')
    for key in ('aliases', 'brands', 'channels', 'sources', 'contacts'):
        if key in company and not isinstance(company[key], list):
            raise ValueError(key + '必须为列表')
    for key in ('aliases', 'brands', 'channels'):
        if not all(isinstance(v,str) for v in company.get(key,[])):
            raise ValueError(key + '必须为文本列表')
    for key in ('listing', 'revenue', 'fit'):
        if not isinstance(company.get(key), dict):
            raise ValueError('缺少' + key)
    if company['listing'].get('status') not in ('listed', 'listed_parent', 'unlisted', 'unknown'):
        raise ValueError('上市状态无效')
    if company.get('credit_code') is not None and not isinstance(company['credit_code'],str):
        raise ValueError('统一社会信用代码必须为文本')
    if credit_code(company.get('credit_code')) and not re.fullmatch(r'[0-9ABCDEFGHJKLMNPQRTUWXY]{18}',credit_code(company['credit_code'])):
        raise ValueError('统一社会信用代码格式无效，未知值使用null')
    if not isinstance(company['fit'].get('pain_hypotheses',[]),list) or not all(isinstance(v,str) for v in company['fit'].get('pain_hypotheses',[])):
        raise ValueError('pain_hypotheses必须为文本列表')
    ids = set()
    for s in company.get('sources', []):
        if not isinstance(s,dict) or not public_url(s.get('url')) or not isinstance(s.get('id'),str) or not s['id'] or s['id'] in ids:
            raise ValueError('来源必须有唯一ID和有效HTTP链接')
        ids.add(s['id'])
    for c in company.get('contacts', []):
        if not isinstance(c,dict) or not public_url(c.get('url')):
            raise ValueError('触达入口必须为公开网页链接')
    for key in ('amount_cny', 'upper_bound_cny', 'lower_bound_cny'):
        n=company['revenue'].get(key)
        if n is not None and not number(n):
            raise ValueError('营收金额必须为非负有限数值或null')
    revenue=company['revenue']
    lower,amount,upper=(revenue.get(k) for k in ('lower_bound_cny','amount_cny','upper_bound_cny'))
    if (number(lower) and number(upper) and lower>upper) or (number(amount) and number(lower) and amount<lower) or (number(amount) and number(upper) and amount>upper):
        raise ValueError('营收上下界或金额相互矛盾')
    for key,allowed in (('signals',set(SIGNAL_WEIGHTS)),('cautions',CAUTIONS)):
        items=company['fit'].get(key,[])
        if not isinstance(items,list):
            raise ValueError(key+'必须为带来源的列表')
        for item in items:
            if not isinstance(item,dict) or item.get('dimension' if key=='signals' else 'kind') not in allowed or not isinstance(item.get('evidence'),str) or not item['evidence'].strip():
                raise ValueError('画像信号或风险标注格式无效')
            refs=item.get('source_ids')
            if not isinstance(refs,list) or not refs or not all(isinstance(v,str) for v in refs) or not set(refs).issubset(ids):
                raise ValueError('画像判断必须引用已有来源')
    for key in ('listing','revenue'):
        refs=company[key].get('source_ids',[])
        if not isinstance(refs,list) or not all(isinstance(v,str) for v in refs) or not set(refs).issubset(ids):
            raise ValueError('证据引用了不存在的来源')

def merge_report(previous, research, now):
    result = copy.deepcopy(previous)
    stamp = now.isoformat(timespec='seconds')
    for key in ('queries','errors'):
        if not isinstance(research.get(key,[]),list) or not all(isinstance(v,str) for v in research.get(key,[])):
            raise ValueError(key+'必须为文本列表')
    if research.get('status','success') not in ('success','partial','failed'):
        raise ValueError('采集状态无效')
    if research.get('status') == 'failed':
        result['run']={'status':'failed','attempted_at':stamp,'errors':research.get('errors') or ['检索失败，保留上次结果']}
        return result
    incoming = research.get('companies', [])
    if not isinstance(incoming,list):
        raise ValueError('companies必须为列表')
    for c in incoming:
        validate(c)
    records = copy.deepcopy(previous.get('companies', []))
    new_ids, updated_ids = set(), set()
    for item in incoming:
        c=copy.deepcopy(item)
        if c.get('credit_code') is not None:
            c['credit_code']=credit_code(c['credit_code'])
        keys={normalize(c['name']), *(normalize(x) for x in c.get('aliases',[]))}
        matches=[]
        for old in records:
            if c.get('credit_code') and old.get('credit_code') and c['credit_code']!=credit_code(old['credit_code']):
                continue
            oldkeys={normalize(old['name']), *(normalize(x) for x in old.get('aliases',[]))}
            if keys & oldkeys or (c.get('credit_code') and c.get('credit_code')==credit_code(old.get('credit_code'))):
                matches.append(old)
        if len(matches)>1:
            raise ValueError('主体别名对应多家公司，请先核对主体，禁止模糊合并')
        if matches:
            old=matches[0]
            c['id']=old['id'];c['first_seen']=old['first_seen'];c['name']=old['name']
            if not c.get('credit_code') and old.get('credit_code'):
                c['credit_code']=old['credit_code']
            if c['id'] not in new_ids:
                updated_ids.add(c['id'])
            c['aliases']=sorted(set(old.get('aliases',[])+item.get('aliases',[])+[item['name']])-{c['name']})
            if old.get('qualification',{}).get('status')=='excluded':
                c['historical_exclusion']=old['qualification']['reasons']
                c['exclusion_evidence']=copy.deepcopy(old.get('exclusion_evidence') or {'reasons':old['qualification']['reasons'],'sources':old.get('sources',[]),'observed_at':old.get('last_verified')})
            records[records.index(old)]=c
        else:
            identity='credit:'+c['credit_code'].upper() if c.get('credit_code') else 'name:'+normalize(c['name'])
            c['id']='co-'+hashlib.sha256(identity.encode()).hexdigest()[:16]
            new_ids.add(c['id'])
            c['first_seen']=c.get('first_seen',now.date().isoformat());records.append(c)
        c['last_seen']=now.date().isoformat()
        c['last_verified']=now.date().isoformat()
    for c in records:
        c['qualification']=qualify(c,now)
    if len({c['id'] for c in records}) != len(records):
        raise ValueError('企业ID重复，请核对主体身份后再发布')
    queries=research.get('queries',[])
    result.update(schema_version=1,date=now.date().isoformat(),generated_at=stamp,companies=records)
    result['run']={'status':research.get('status','success'),'attempted_at':stamp,
                   'new_count':len(new_ids),'updated_count':len(updated_ids),'query_count':len(queries),
                   'queries':queries,'source_count':len({s['url'] for c in incoming for s in c.get('sources',[])}),
                   'summary':research.get('summary',''),'errors':research.get('errors',[])}
    return refresh_rankings(result,now)

def atomic_write(path, value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    name=None
    try:
        with tempfile.NamedTemporaryFile('w',encoding='utf-8',dir=path.parent,delete=False) as f:
            name=f.name;json.dump(value,f,ensure_ascii=False,indent=2);f.write('\n');f.flush();os.fsync(f.fileno())
        os.replace(name,path)
    finally:
        if name and os.path.exists(name):os.unlink(name)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--research',required=True);parser.add_argument('--out',default='prospects.json')
    args=parser.parse_args();path=Path(args.out)
    previous=json.loads(path.read_text()) if path.exists() else {}
    research=json.loads(Path(args.research).read_text())
    if research.get('status')!='failed' and not research.get('queries'):
        raise ValueError('缺少实际检索记录；拒绝伪造更新成功')
    result=merge_report(previous,research,datetime.now(ZoneInfo('Asia/Shanghai')))
    atomic_write(path,result)
    print(json.dumps({'date':result.get('date'),'run':result['run'],'counts':{s:sum(c['qualification']['status']==s for c in result.get('companies',[])) for s in ('eligible','review','excluded')}},ensure_ascii=False))
    return 1 if research.get('status')=='failed' else 0

if __name__=='__main__': raise SystemExit(main())
