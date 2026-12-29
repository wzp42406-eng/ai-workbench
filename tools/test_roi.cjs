// Run with node tools/test_roi.cjs. No network, external libraries or customer data.
const assert=require('node:assert/strict');
const fs=require('node:fs'),path=require('node:path');
const src=fs.readFileSync(path.join(__dirname,'..','roi.html'),'utf8').split('<script>').slice(1).join('<script>').split('</script>')[0];
new Function(src);
const {sample,estimate,project}=new Function(src.slice(0,src.indexOf('function mount('))+';return {sample,estimate,project};')();
let s=sample(),x=estimate(s);
assert.deepEqual([x.initial,x.ongoing,x.total,x.investment,x.net,x.net3,x.cash],[-64,768,704,36256,21344,79392,-28576]);
assert.equal(x.roi.toFixed(2),'58.87');
assert.equal(estimate(s,0).initial,-64);
assert(estimate(s,0).net<x.net&&estimate(s,2).net>x.net);
s.base='d';x=estimate(s);
assert.deepEqual([x.net,x.net3,x.annual,x.initial],[5984,-33888,-19936,216]);
assert(x.selected.filter(t=>t.r.role!==0).every(t=>t.delta===0));
s.fees.dYear=15000;s.fees.dOnce=2000;
assert.equal(estimate(s).net3,x.net3+3*15000+2000);
s.active[0]=false;
s.verified=true;s.summary='internal';s.income=999888;
let demo=project(s,false,false);
assert.deepEqual(demo.roles,['财务','运营']);
assert.equal(demo.rows.length,2);
assert(!('b' in demo.rows[0]));
for(const field of ['summary','income','rate','fees','opportunities','system','platform'])assert(!(field in demo));
assert.equal(estimate(demo).total,0);
for(const mode of ['b','d']){
  s.base=mode;
  for(let i=0;i<3;i++){
    const v=estimate(s,i),w=estimate(project(s,true,false),i);
    for(const k of ['total','initial','ongoing','net','old3','new3','cash','roi'])assert.equal(v[k],w[k]);
  }
}
s=sample();s.rows=[{...s.rows[0],freq:'按次',unit:'分钟',times:5,n:2,b:45,a:15}];
assert.equal(estimate(s).total,5);
for(const [freq,val] of [['每周',240],['每天',1200],['每月',60],['每年',5],['一次性',1]]){
  s.rows[0].freq=freq;assert.equal(estimate(s).total,val);
}
s.rows[0].freq='每周';s.rows[0].a=55;
assert.equal(estimate(s,2).total,estimate(s,0).total);
s.rows[0].a=0;s.high=200;
assert.equal(estimate(s,2).ar,0);
s.fees.connect=s.fees.license=0;assert.equal(estimate(s).roi,null);
s=sample();s.opportunities[0].amount=1000000;s.opportunities[0].percent=25;
assert.equal(estimate(s).net,21344);
assert.equal(project(s,true,true).opportunities[0].percent,25);
s.days=250;s.hpd=7;s.weeks=49;s.active.fill(true);s.rows.forEach(t=>t.on=true);
for(const mode of ['b','d']){
  s.base=mode;
  for(let i=0;i<3;i++){
    const y=estimate(s,i);
    assert(Math.abs(y.old1-y.new1-y.net)<1e-6);
    assert(Math.abs(y.old3-y.new3-y.net3)<1e-6);
    assert(Math.abs(y.net+2*y.annual-y.net3)<1e-6);
  }
}
console.log('ROI calculations, scenario bounds, projections and isolation passed.');

// Customer-visible summary periods must reconcile with both TCO and hours.
const periodRows=new Function(src.slice(src.indexOf('  function periodRows('),src.indexOf('  const norm='))+';return periodRows;')();
const base=sample(),first=periodRows(estimate(base),1);
assert.deepEqual([first.start,first.end,first.delta],[1176,472,704]);
assert.deepEqual(first.roles.map(v=>[base.roles[v.k],v.net]),[['运营',480],['财务',144],['IT',80]]);
assert.equal(periodRows(estimate(base),0).delta,64);
assert.equal(periodRows(estimate(base),3).delta,2240);
for (const m of ['b','d']){
  base.base=m;
  for(const scenario of [0,1,2]){
    const v=estimate(base,scenario);
    for(const p of [0,1,3]){
      const o=periodRows(v,p), f=p||1/12;
      assert(Math.abs(o.delta-(v.ongoing*f+(p?v.initial:0)))<1e-6);
      const work=o.roles.reduce((r,t)=>r+t.net*base.rate[t.k],0);
      const out=(v.year-v.oldYear)*f+(p?v.fixed-v.oldFixed:0);
      assert(Math.abs(work-out-(!p?v.annual/12:p===3?v.net3:v.net))<1e-6);
      assert(Math.abs(o.delta-periodRows(estimate(project(base,false,false),scenario),p).delta)<1e-6);
    }
  }
}
base.rows=base.rows.filter(t=>t.freq==='一次性');
assert.equal(periodRows(estimate(base),0).roles.length,0);
console.log('Overview: monthly, first year and three years match the report.');
