"""Business contracts: false qualification, identity splits and destructive refreshes."""
import copy
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo
try:
    from prospects import qualify, merge_report, rank_company, refresh_rankings
except ImportError:
    qualify = merge_report = None

NOW = datetime(2026, 12, 4, 8, 30, tzinfo=ZoneInfo('Asia/Shanghai'))
def company(name='测试经营主体有限公司'):
    return {'name': name, 'aliases': [], 'sector': '跨境电商', 'city': '宁波',
            'business': '多渠道家居用品零售', 'scale': '多渠道运营', 'channels': ['Amazon'],
            'listing': {'status': 'unlisted', 'as_of': '2026-12-04', 'source_ids': ['s1'], 'evidence': '核对主体及境内外上市资料'},
            'revenue': {'amount_cny': 500000000, 'upper_bound_cny': None, 'period': '2025', 'metric': 'revenue', 'confidence': 'high', 'scope': 'entity', 'source_ids': ['s1'], 'evidence': '2025年度营业收入5亿元'},
            'sources': [{'id':'s1', 'url':'https://example.org/company', 'title':'经营资料', 'publisher':'企业', 'kind':'official', 'published_at':'2026-06-01', 'accessed_at':'2026-12-04'}],
            'contacts': [{'label':'官网商务合作','url':'https://example.org/contact','kind':'official'}],
            'fit': {'priority':'high','reason':'多渠道核算','pain_hypotheses':['跨平台SKU贡献利润口径待验证'],'validation_question':'现有报表如何对账？','opener':'了解跨渠道经营分析需求'}}

class ProspectsTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(callable(qualify), 'prospects qualifier is not implemented')
    def test_threshold_boundary_and_listed_exclusion(self):
        c=company(); c['revenue']['amount_cny']=5000000000
        self.assertEqual(qualify(c,NOW)['status'],'eligible')
        c['revenue']['amount_cny']=5000000001
        self.assertEqual(qualify(c,NOW)['status'],'excluded')
        c=company(); c['listing']['status']='listed'
        self.assertEqual(qualify(c,NOW)['status'],'excluded')
    def test_unknown_gmv_sales_and_old_revenue_are_not_qualified(self):
        for patch in ({'amount_cny':None},{'metric':'gmv'},{'metric':'sales'},{'period':'2024'},{'scope':'unknown'},{'confidence':'low'},{'upper_bound_cny':6000000000}):
            c=company(); c['revenue'].update(patch)
            self.assertEqual(qualify(c,NOW)['status'],'review',patch)
        c=company();c['listing']['status']='unknown'
        self.assertEqual(qualify(c,NOW)['status'],'review')
    def test_missing_evidence_or_stale_listing_is_review(self):
        for change in ('sources','listing'):
            c=company()
            if change=='sources':c['sources']=[]
            else:c['listing']['as_of']='2025-01-01'
            self.assertEqual(qualify(c,NOW)['status'],'review')
    def test_alias_dedup_preserves_first_seen_and_updates_entity(self):
        a=company(); a['aliases']=['测试品牌'];a['first_seen']='2026-12-01'
        prev=merge_report({}, {'companies':[a], 'queries':['q']}, NOW)
        b=company('测试品牌'); b['aliases']=[a['name']];b['business']='新业务信息'
        result=merge_report(prev,{'companies':[b],'queries':['q2']},NOW)
        self.assertEqual(len(result['companies']),1)
        self.assertEqual(result['companies'][0]['name'],a['name'])
        self.assertEqual(result['companies'][0]['first_seen'],'2026-12-01')
        self.assertEqual(result['run']['new_count'],0)
    def test_exclusion_survives_later_missing_fields(self):
        a=company();a['listing']['status']='listed'
        prev=merge_report({}, {'companies':[a]}, NOW)
        b=company();b['listing']['status']='unknown'
        result=merge_report(prev,{'companies':[b]},NOW)
        self.assertEqual(result['companies'][0]['qualification']['status'],'excluded')
    def test_failed_run_does_not_advance_success_date_or_remove_records(self):
        prev=merge_report({}, {'companies':[company()]}, NOW)
        result=merge_report(prev,{'status':'failed','errors':['检索不可用'],'companies':[]},NOW)
        self.assertEqual(result['generated_at'],prev['generated_at'])
        self.assertEqual(result['companies'],prev['companies'])
        self.assertEqual(result['run']['status'],'failed')
    def test_invalid_candidate_is_rejected_without_hiding_it(self):
        c=company();c['sources'][0]['url']='javascript:alert(1)'
        with self.assertRaises(ValueError):merge_report({}, {'companies':[c]},NOW)
    def test_search_snippets_cannot_confirm_qualification(self):
        c=company();c['sources'][0]['kind']='search_only'
        self.assertEqual(qualify(c,NOW)['status'],'review')
    def test_exclusion_retains_clickable_evidence(self):
        a=company();a['listing']['status']='listed'
        previous=merge_report({}, {'companies':[a]}, NOW)
        b=company();b['listing']['status']='unknown';b['sources'][0]['url']='https://example.org/new'
        result=merge_report(previous,{'companies':[b]},NOW)
        self.assertEqual(result['companies'][0]['exclusion_evidence']['sources'][0]['url'],'https://example.org/company')
    def test_untrusted_or_old_large_revenue_is_review(self):
        for patch in ({'period':'2022'},{'confidence':'low'},{'conflicting':True},{'scope':'unknown'}):
            c=company();c['revenue']['amount_cny']=4000000000;c['revenue'].update(patch)
            self.assertEqual(qualify(c,NOW)['status'],'review')
        c=company();c['listing']['status']='listed';c['sources'][0]['kind']='search_only'
        self.assertEqual(qualify(c,NOW)['status'],'review')
    def test_same_name_different_credit_codes_have_distinct_ids(self):
        a=company();a['credit_code']='91330205357750154E'
        b=company();b['credit_code']='9137080006594335X5'
        report=merge_report({}, {'companies':[a,b]}, NOW)
        self.assertEqual(len({c['id'] for c in report['companies']}),2)
    def test_recheck_does_not_erase_known_credit_code(self):
        a=company();a['credit_code']='91330205357750154E'
        report=merge_report({}, {'companies':[a]}, NOW)
        updated=merge_report(report, {'companies':[company()]}, NOW)
        self.assertEqual(updated['companies'][0]['credit_code'],'91330205357750154E')
    def test_invalid_nested_lists_and_queries_rejected(self):
        c=company();c['fit']['pain_hypotheses']='one string'
        with self.assertRaises(ValueError):merge_report({}, {'companies':[c]},NOW)
        with self.assertRaises(ValueError):merge_report({}, {'companies':[company()],'queries':'bad'},NOW)
    def test_duplicate_in_one_batch_counts_once(self):
        report=merge_report({}, {'companies':[company(),company()]}, NOW)
        self.assertEqual((report['run']['new_count'],report['run']['updated_count']),(1,0))
    def test_credit_code_case_and_whitespace_do_not_split_entity(self):
        a=company();a['credit_code']='91330205357750154E'
        b=company();b['credit_code']=' 91330205357750154e '
        report=merge_report({}, {'companies':[a,b]}, NOW)
        self.assertEqual(len(report['companies']),1)
    def test_unknown_credit_code_rejected_instead_of_merging_companies(self):
        a=company('甲有限公司');a['credit_code']='未知'
        b=company('乙有限公司');b['credit_code']='未知'
        with self.assertRaises(ValueError):merge_report({}, {'companies':[a,b]}, NOW)
    def test_revenue_priority_boundaries(self):
        for amount,tier in ((99999999,'small'),(100000000,'preferred'),(2000000000,'preferred'),(2000000001,'secondary'),(5000000000,'secondary')):
            c=company();c['revenue']['amount_cny']=amount
            self.assertEqual(rank_company(c,NOW)['revenue_tier'],tier)
    def test_gmv_old_and_cross_band_ranges_do_not_get_preferred_tier(self):
        for patch in ({'metric':'gmv'},{'period':'2024'},{'amount_cny':None,'upper_bound_cny':900000000},{'upper_bound_cny':3000000000}):
            c=company();c['revenue'].update(patch)
            self.assertEqual(rank_company(c,NOW)['revenue_tier'],'unknown')
    def test_matching_requires_source_backed_signals_not_model_priority(self):
        c=company();c['fit']['priority']='high'
        self.assertFalse(rank_company(c,NOW)['highlight'])
        c['fit']['signals']=[{'dimension':'data_complexity','evidence':'多平台与海外仓','source_ids':['s1']},{'dimension':'operating_change','evidence':'新增线上渠道','source_ids':['s1']}]
        self.assertTrue(rank_company(c,NOW)['highlight'])
        c['sources'][0]['kind']='search_only'
        self.assertFalse(rank_company(c,NOW)['highlight'])
    def test_high_match_review_is_explicit_and_excluded_never_highlighted(self):
        c=company();c['fit']['signals']=[{'dimension':'analysis_need','evidence':'公开访谈提到跨平台核算需求','source_ids':['s1']}]
        c['listing']['status']='unknown'
        self.assertEqual(rank_company(c,NOW)['highlight_label'],'高匹配 · 优先核验')
        c['listing']['status']='listed'
        self.assertFalse(rank_company(c,NOW)['highlight'])
    def test_preferred_revenue_then_matching_order(self):
        a=company('普通画像');b=company('高匹配画像');big=company('大体量高匹配')
        b['fit']['signals']=[{'dimension':'analysis_need','evidence':'有经营分析需求线索','source_ids':['s1']}]
        big['fit']['signals']=copy.deepcopy(b['fit']['signals']);big['revenue']['amount_cny']=4000000000
        report=merge_report({}, {'companies':[big,a,b]},NOW)
        self.assertEqual([c['name'] for c in report['companies']],['高匹配画像','普通画像','大体量高匹配'])
    def test_old_30_billion_gate_does_not_override_new_policy(self):
        c=company();c['revenue']['amount_cny']=4000000000;c['historical_exclusion']=['公开营业收入超过30亿元']
        self.assertEqual(qualify(c,NOW)['status'],'eligible')
        c['historical_exclusion'].append('已上市或为上市集团控股主体')
        self.assertEqual(qualify(c,NOW)['status'],'excluded')
    def test_policy_refresh_does_not_fake_new_research(self):
        report=merge_report({}, {'companies':[company()]},NOW)
        before=copy.deepcopy(report)
        refreshed=refresh_rankings(report,NOW)
        self.assertEqual(refreshed['generated_at'],before['generated_at'])
        self.assertEqual(refreshed['run'],before['run'])
        self.assertEqual(refreshed['companies'][0]['last_verified'],before['companies'][0]['last_verified'])
    def test_unsupported_fit_signal_is_rejected(self):
        c=company();c['fit']['signals']=[{'dimension':'data_complexity','evidence':'复杂','source_ids':['absent']}]
        with self.assertRaises(ValueError):merge_report({}, {'companies':[c]},NOW)
    def test_reliable_lower_bound_over_50_is_excluded_and_not_red(self):
        for upper in (None,7000000000):
            c=company();c['revenue'].update(amount_cny=None,lower_bound_cny=6000000000,upper_bound_cny=upper)
            c['fit']['signals']=[{'dimension':'analysis_need','evidence':'经营分析需求','source_ids':['s1']}]
            self.assertEqual(qualify(c,NOW)['status'],'excluded')
            self.assertFalse(rank_company(c,NOW)['highlight'])
    def test_contradictory_revenue_bounds_rejected(self):
        c=company();c['revenue'].update(amount_cny=None,lower_bound_cny=6000000000,upper_bound_cny=4000000000)
        with self.assertRaises(ValueError):merge_report({}, {'companies':[c]},NOW)
    def test_distinct_legal_entities_do_not_merge_on_shared_brand(self):
        a=company('甲有限公司');a['brands']=['同品牌']
        b=company('乙有限公司');b['brands']=['同品牌']
        result=merge_report({}, {'companies':[a,b]},NOW)
        self.assertEqual(len(result['companies']),2)

if __name__=='__main__': unittest.main()
