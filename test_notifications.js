// Run with: node --test test_notifications.js
// Execute the shipped PAGE script; this DOM stub checks behavior, not browser layout.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const vm = require('node:vm');

const source = readFileSync(__dirname + '/cdtracker.py', 'utf8');
const page = source.split('PAGE = r"""')[1].split('"""')[0];
const script = [...page.matchAll(/<script>([\s\S]*?)<\/script>/g)].at(-1)[1];
const albums = [{id:1, artist:'Artist', album:'Album', status:'owned', rating:0}];
const candidates = [{artist:'First', album:'One'}, {artist:'Second', album:'Two'}];
const json = (value, status=200) => new Response(JSON.stringify(value), {
  status, headers:{'Content-Type':'application/json'},
});
const flush = () => new Promise(resolve => setImmediate(resolve));
const deferred = () => {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return {promise, resolve};
};

async function app({initial=json(albums), storageBlocked=false}={}) {
  const nodes = new Map(), calls = [], downloads = [], timers = new Map();
  let timerId = 0;
  function node(id='') {
    const classes = new Set();
    return {id, dataset:{}, value:'', innerHTML:'', textContent:'', hidden:false,
      disabled:false, files:[], attrs:{},
      classList:{add:c=>classes.add(c), remove:c=>classes.delete(c),
        contains:c=>classes.has(c), toggle(c,on){
          on ??= !classes.has(c); if(on)classes.add(c);else classes.delete(c);
        }},
      setAttribute(k,v){this.attrs[k]=String(v)},
      getAttribute(k){return this.attrs[k]},
      addEventListener(){}, focus(){this.focused=true}, scrollIntoView(){},
      appendChild(){}, remove(){},
      click(){if(this.download)downloads.push({name:this.download,href:this.href})},
    };
  }
  for(const match of page.matchAll(/\bid=(?:"([^"]+)"|([\w-]+))/g)) {
    const id = match[1] || match[2]; nodes.set(id,node(id));
  }
  const tabs = ['collection','ordered','wishlist','recommended'].map(view => {
    const el=node();el.dataset.view=view;return el;
  });
  const chips = ['all','unripped','attention','unrated','recent'].map(c => {
    const el=node();el.dataset.c=c;return el;
  });
  const controls = [nodes.get('enbtn'),nodes.get('recbtn'),node(),node()];
  const queue = [{path:'/api/cds', response:initial}];
  const context = vm.createContext({
    console, Blob, AbortController,
    URL:{createObjectURL:()=> 'blob:test', revokeObjectURL(){}},
    innerWidth:1280, confirm:()=>true,
    localStorage:{getItem(){if(storageBlocked)throw Error('blocked');return null},
      setItem(){if(storageBlocked)throw Error('blocked')}},
    matchMedia:()=>({matches:false, addEventListener(){}}), addEventListener(){},
    setTimeout(fn,ms){timers.set(++timerId,{fn,ms});return timerId},
    clearTimeout:id=>timers.delete(id),
    document:{body:node('body'), head:node('head'),
      getElementById:id=>{assert.ok(nodes.has(id),`Unknown DOM id: ${id}`);return nodes.get(id)},
      createElement:()=>node(), querySelector:()=>null,
      querySelectorAll(selector){
        if(selector=='.view')return tabs;
        if(selector=='.chip')return chips;
        if(selector.includes('[data-action]'))return controls;
        return [];
      }},
    async fetch(path,options={}) {
      calls.push({path, options});
      const next=queue.shift();
      assert.ok(next, `Unexpected fetch: ${path}`);
      assert.equal(path,next.path);
      if(next.response instanceof Error)throw next.response;
      return await next.response;
    },
  });
  context.window=context;
  vm.runInContext(script,context,{filename:'cdtracker.PAGE.js'});
  await flush();
  return {nodes, calls, controls, downloads, timers, context,
    run:code=>vm.runInContext(code,context),
    queue(path,response){queue.push({path,response})},
    get message(){return nodes.get('msg').textContent + nodes.get('errorMsg').textContent},
    get kind(){return nodes.get('notice').dataset.kind},
    get rows(){return JSON.parse(vm.runInContext('JSON.stringify(rows)',context))},
    async tick(ms){
      for(const [id,timer] of [...timers])if(timer.ms===ms){timers.delete(id);timer.fn()}
      await flush();
    },
  };
}

test('blocked storage does not stop initial load or view switching', async()=>{
  const a=await app({storageBlocked:true});
  assert.equal(a.rows.length,1);
  a.run("setMode('grid')");
  assert.match(a.nodes.get('list').innerHTML,/class=covers/);
});

test('initial load fails visibly, retries, and later refresh failure preserves rows',async()=>{
  const a=await app({initial:new TypeError('offline')});
  assert.match(a.nodes.get('list').innerHTML,/Collection could not load/);
  assert.doesNotMatch(a.nodes.get('list').innerHTML,/class=skel/);
  assert.equal(a.nodes.get('retry').hidden,false);
  a.queue('/api/cds',json(albums));await a.run('load(true)');
  assert.match(a.message,/Collection refreshed/);
  const html=a.nodes.get('list').innerHTML;
  a.queue('/api/cds',json({error:'Database unavailable'},500));await a.run('load(true)');
  assert.equal(a.kind,'error');assert.equal(a.nodes.get('list').innerHTML,html);
  assert.deepEqual(a.rows,albums);
});

test('API reports HTTP, network, malformed JSON and unexpected payload failures',async()=>{
  const a=await app();
  for(const response of [json({},503),new TypeError('offline'),
    new Response('<html>failure</html>'),json(null),json(42),json([])]){
    a.queue('/api/rate',response);
    const result=await a.run("api('/api/rate',{id:1,rating:2})");
    assert.ok(result.error);assert.equal(a.kind,'error');
    assert.doesNotMatch(a.message,/Success:/);
  }
  a.queue('/api/cds',json({wrong:'shape'}));await a.run('load(true)');
  assert.match(a.message,/unexpected response/);assert.deepEqual(a.rows,albums);
});

const outcomes=[
  {call:'add()',path:'/api/add',result:{added:true},match:/Added Artist/,
    setup:a=>{a.nodes.get('qa').value='Artist';a.nodes.get('qb').value='Album'}},
  {call:'rate(1,3)',path:'/api/rate',result:{ok:true},match:/Rating saved: 3 stars/},
  {call:'rate(1,3)',path:'/api/rate',result:{ok:true},match:/Rating cleared/,
    setup:a=>a.run('rows[0].rating=3')},
  ...Object.entries({wanted:/Added to wishlist/,ordered:/Marked as ordered/,
    owned:/Marked as arrived/,dismissed:/Album dismissed/}).map(([status,match])=>({
      call:`setst(1,'${status}')`,path:'/api/status',result:{ok:true},match,
    })),
  {call:'setRip(1,true)',path:'/api/rip-status',result:{ok:true},match:/Marked as ripped/},
  {call:'setRip(1,false)',path:'/api/rip-status',result:{ripped:0},match:/Marked as not ripped/},
  {call:'setRip(1,false)',path:'/api/rip-status',result:{ripped:1},match:/still on the NAS/},
  {call:'del(1)',path:'/api/delete',result:{ok:true},match:/CD removed/},
  {call:'scan()',path:'/api/scan',result:{ripped:1,attention:0,orphans:[]},match:/Scan finished/},
  {call:'enr()',path:'/api/enrich',result:{enriched:2,failed:0},match:/2 albums updated/},
  {call:'rec()',path:'/api/recommend',result:{added:2},match:/2 new recommendations/},
];

test('every ordinary mutation reports success and preserves server errors',async t=>{
  for(const outcome of outcomes)await t.test(outcome.call+' '+outcome.match,async()=>{
    const a=await app();outcome.setup?.(a);
    a.queue(outcome.path,json(outcome.result));a.queue('/api/cds',json(albums));
    await a.run(outcome.call);assert.match(a.message,outcome.match);
    assert.equal(a.kind,'success');assert.ok(a.controls.every(el=>!el.disabled));
    outcome.setup?.(a);
    a.queue(outcome.path,json({error:'Deliberate test failure'},500));
    await a.run(outcome.call);assert.match(a.message,/Deliberate test failure/);
    assert.equal(a.kind,'error');assert.ok(a.controls.every(el=>!el.disabled));
  });
});

test('empty and duplicate adds give feedback without claiming success',async()=>{
  const a=await app();await a.run('add()');
  assert.equal(a.calls.length,1);assert.match(a.message,/Enter an artist/);
  a.nodes.get('qa').value='Artist';a.queue('/api/add',json({added:false}));
  await a.run('add()');assert.match(a.message,/already tracked/);
  assert.equal(a.kind,'info');assert.equal(a.nodes.get('qa').value,'Artist');
});

test('partial artwork, scan attention and saved-refresh failure are warnings',async()=>{
  const a=await app();
  a.queue('/api/enrich',json({enriched:2,failed:1}));a.queue('/api/cds',json(albums));
  await a.run('enr()');assert.equal(a.kind,'warning');assert.match(a.message,/1 lookup failed/);
  a.queue('/api/scan',json({ripped:1,attention:1,orphans:[]}));a.queue('/api/cds',json(albums));
  await a.run('scan()');assert.equal(a.kind,'warning');assert.match(a.message,/1 need a check/);
  a.queue('/api/rate',json({ok:true}));a.queue('/api/cds',new TypeError('offline'));
  await a.run('rate(1,4)');assert.equal(a.kind,'warning');
  assert.match(a.message,/Rating saved: 4 stars/);assert.match(a.message,/could not refresh/);
  assert.deepEqual(a.rows,albums);
});

test('NAS candidates survive failure and only the added candidate is removed',async()=>{
  const a=await app();a.context._orphans=structuredClone(candidates);a.run('showOrphans()');
  const html=a.nodes.get('orphanbox').innerHTML;
  a.queue('/api/add',json({error:'try again'},500));await a.run('pickOrphan(0)');
  assert.equal(a.nodes.get('orphanbox').innerHTML,html);assert.equal(a.kind,'error');
  a.queue('/api/add',json({added:true}));a.queue('/api/cds',json(albums));
  await a.run('pickOrphan(0)');assert.match(a.message,/Added First — One/);
  assert.match(a.nodes.get('orphanbox').innerHTML,/Second/);
  assert.doesNotMatch(a.nodes.get('orphanbox').innerHTML,/First/);
});

test('barcode choices survive failure and successful choice confirms addition',async()=>{
  const a=await app();a.queue('/api/barcode',json({candidates}));
  await a.run("barcodeFlow('12345678')");assert.match(a.message,/2 barcode matches found/);
  const html=a.nodes.get('candbox').innerHTML;
  a.queue('/api/add',json({error:'try again'},500));await a.run('pickBarcode(1)');
  assert.equal(a.nodes.get('candbox').innerHTML,html);assert.equal(a.kind,'error');
  a.queue('/api/add',json({added:true}));a.queue('/api/cds',json(albums));
  await a.run('pickBarcode(1)');assert.match(a.message,/Added Second — Two from its barcode/);
  assert.equal(a.nodes.get('candbox').innerHTML,'');
});

test('barcode lookup covers no match, failure, and automatic single match',async()=>{
  const a=await app();a.queue('/api/barcode',json({candidates:[]}));
  await a.run("barcodeFlow('12345678')");assert.equal(a.kind,'warning');
  assert.match(a.message,/No match for barcode/);
  a.queue('/api/barcode',json({error:'Lookup unavailable'},503));
  await a.run("barcodeFlow('12345678')");assert.match(a.message,/Lookup unavailable/);
  a.queue('/api/barcode',json({candidates:candidates.slice(0,1)}));
  a.queue('/api/add',json({added:true}));a.queue('/api/cds',json(albums));
  await a.run("barcodeFlow('12345678')");assert.equal(a.kind,'success');
  assert.match(a.message,/Added First — One from its barcode/);
});

test('the Add dialog closes over barcode matches but stays open when there are none',async()=>{
  const a=await app();a.run('toggleAdd(true)');
  a.queue('/api/barcode',json({candidates:[]}));await a.run("barcodeFlow('12345678')");
  assert.equal(a.nodes.get('addpanel').hidden,false);
  a.queue('/api/barcode',json({candidates}));await a.run("barcodeFlow('12345678')");
  assert.equal(a.nodes.get('addpanel').hidden,true);
});

test('a new barcode or photo lookup clears choices from the previous lookup',async()=>{
  for(const call of ["barcodeFlow('87654321')",'bcPhoto()']){
    for(const response of [()=>json({candidates:[]}),()=>json({error:'Lookup unavailable'},503)]){
      const a=await app();a.queue('/api/barcode',json({candidates}));
      await a.run("barcodeFlow('12345678')");
      assert.match(a.nodes.get('candbox').innerHTML,/First/);
      a.nodes.get('bcfile').files=[{size:10,type:'image/jpeg'}];
      a.queue(call==='bcPhoto()'?'/api/barcode-photo':'/api/barcode',response());
      await a.run(call);
      assert.equal(a.nodes.get('candbox').innerHTML,'');
      assert.equal(a.context._barcodeCands.length,0);
    }
  }
});

test('an empty successful HTTP response cannot claim a rating was saved',async()=>{
  const a=await app();a.queue('/api/rate',json({}));
  await a.run('rate(1,2)');assert.equal(a.kind,'error');
  assert.doesNotMatch(a.message,/Rating saved/);
  assert.equal(a.calls.length,2,'Invalid mutation response must not start a success refresh');
});

test('photo validation and server errors reach the same notification surface',async()=>{
  const a=await app();a.nodes.get('bcfile').files=[{size:10000001}];
  await a.run('bcPhoto()');assert.match(a.message,/10 MB/);assert.equal(a.calls.length,1);
  // No browser image decoder in this VM: exercise the actual server fallback.
  a.nodes.get('bcfile').files=[{size:10,type:'image/jpeg'}];
  a.queue('/api/barcode-photo',json({error:'No readable barcode'},400));
  await a.run('bcPhoto()');assert.match(a.message,/No readable barcode/);
  assert.equal(a.kind,'error');
  a.queue('/api/barcode-photo',json({candidates}));await a.run('bcPhoto()');
  assert.match(a.message,/2 barcode matches found/);
});

test('exports report download requests and reject server errors without downloads',async()=>{
  for(const format of ['json','csv']){
    const a=await app(),call=`exportCollection({preventDefault(){}},'${format}')`;
    a.queue('/api/export.'+format,format==='json'?json(albums):new Response('artist,album\nA,B',{
      headers:{'Content-Type':'text/csv'},
    }));
    await a.run(call);assert.equal(a.downloads.length,1);assert.equal(a.kind,'success');
    assert.match(a.message,/download requested/);
    for(const response of [json({error:'failed'},500),new Response('bad',{
      headers:{'Content-Type':'text/html'},
    })]){
      a.queue('/api/export.'+format,response);await a.run(call);
      assert.equal(a.kind,'error');assert.equal(a.downloads.length,1);
    }
  }
});

test('overlapping mutations send one POST and release controls after failure',async()=>{
  const a=await app(),pending=deferred();
  a.queue('/api/rate',pending.promise);
  const first=a.run('rate(1,2)');
  assert.ok(a.controls.every(el=>el.disabled));
  await a.run('rate(1,3)');await a.run('scan()');
  assert.equal(a.calls.filter(c=>c.options.method==='POST').length,1);
  pending.resolve(json({error:'Write failed'},500));await first;
  assert.ok(a.controls.every(el=>!el.disabled));assert.match(a.message,/Write failed/);
});

test('older collection response cannot overwrite a newer successful refresh',async()=>{
  const a=await app(),older=deferred();a.queue('/api/cds',older.promise);
  const first=a.run('load(true)');
  const newer=[{...albums[0],rating:5}];a.queue('/api/cds',json(newer));
  await a.run('load(true)');older.resolve(json(albums));await first;
  assert.deepEqual(a.rows,newer);assert.match(a.message,/Collection refreshed/);
});

test('background artwork completion and failure are reported with explicit polling',async()=>{
  for(const result of [{enriched:1,failed:0},{enriched:0,failed:1},{error:'Lookup failed'}]){
    const a=await app();a.nodes.get('qa').value='Artist';
    a.queue('/api/add',json({added:true,enrich_id:'job-1'}));a.queue('/api/cds',json(albums));
    await a.run('add()');assert.match(a.message,/Added Artist/);
    a.queue('/api/enrich-status',json({id:'job-1',running:true}));await a.tick(2000);
    assert.match(a.message,/Added Artist/);
    a.queue('/api/enrich-status',json({id:'job-1',running:false,result}));
    a.queue('/api/cds',json(albums));await a.tick(2000);
    assert.match(a.message,/Artwork lookup/);
    assert.equal(a.kind,result.failed||result.error?'warning':'success');
  }
});

test('background artwork cannot replace an active mutation notification',async()=>{
  for(const pollStarted of [false,true]){
    const a=await app(),rating=deferred(),status=deferred();
    const completed={id:'job-1',running:false,result:{enriched:1,failed:0}};
    const watcher=a.run("watchEnrich('job-1')");
    if(pollStarted){a.queue('/api/enrich-status',status.promise);await a.tick(2000)}
    a.queue('/api/rate',rating.promise);const saving=a.run('rate(1,2)');
    if(pollStarted){status.resolve(json(completed));await flush()}
    else await a.tick(2000);
    assert.match(a.message,/Saving rating/);
    assert.equal(a.calls.filter(c=>c.path==='/api/cds').length,1);
    a.queue('/api/cds',json(albums));rating.resolve(json({ok:true}));await saving;
    assert.match(a.message,/Rating saved/);
    a.queue('/api/enrich-status',json(completed));a.queue('/api/cds',json(albums));
    await a.tick(2000);await watcher;
    assert.match(a.message,/Artwork lookup finished/);assert.equal(a.kind,'success');
  }
});

test('success clears automatically while errors and warnings remain available',async()=>{
  const a=await app();a.run("notify('Saved.','success')");await a.tick(6000);
  assert.equal(a.message,'');assert.equal(a.kind,undefined);
  for(const kind of ['error','warning']){
    a.run(`notify('Check this.','${kind}')`);await a.tick(6000);
    assert.match(a.message,/Check this/);assert.equal(a.kind,kind);
  }
});

test('inline edit saves metadata and theme toggle updates body dataset',async()=>{
  const a=await app();
  a.run("setTheme('light')");
  assert.equal(a.context.document.body.dataset.theme,'light');
  a.run("setTheme('auto')");
  assert.equal(a.context.document.body.dataset.theme,undefined);
  a.queue('/api/edit',json({ok:true}));a.queue('/api/cds',json(albums));
  await a.run("saveEdit({preventDefault(){},target:{elements:{artist:{value:'Artist'},album:{value:'Album'},year:{value:'2001'},tracks:{value:'10'},genre:{value:'Rock'},notes:{value:'Nice'}}}},1)");
  assert.match(a.message,/Album details updated/);
  assert.equal(a.kind,'success');
  const editCall=a.calls.find(c=>c.path==='/api/edit');
  assert.deepEqual(JSON.parse(editCall.options.body),{id:1,artist:'Artist',album:'Album',year:'2001',tracks:'10',genre:'Rock',notes:'Nice'});
});

test('barcode add forwards rich metadata fields and duplicate hint warns while typing',async()=>{
  const a=await app();
  a.nodes.get('qa').value='Artist';a.nodes.get('qb').value='Album';
  a.run('checkDupHint()');
  assert.match(a.nodes.get('dupHint').textContent,/Already tracked in Collection/);
  const rich=[{artist:'New Band',album:'Debut',year:'1999',genre:'Rock',tracks:11,
    mbid:'11111111-2222-3333-4444-555555555555',cover_url:'https://is1-ssl.mzstatic.com/art.jpg'}];
  a.queue('/api/barcode',json({candidates:rich}));
  a.queue('/api/add',json({added:true}));
  a.queue('/api/cds',json(albums));
  await a.run("barcodeFlow('0074643811224')");
  const addCall=a.calls.find(c=>c.path==='/api/add');
  assert.deepEqual(JSON.parse(addCall.options.body),rich[0]);
});

test('live scanner validates GTIN check digits and falls back to photo capture over HTTP',async()=>{
  const a=await app();
  assert.equal(a.run("canLiveScan()"),false);
  assert.equal(a.run("_validGtin('0074643811224')"),true);
  assert.equal(a.run("_validGtin('999999999999')"),false);
  assert.equal(await a.run("_onLiveHit('999999999999')"),false);
  a.queue('/api/barcode',json({candidates:candidates.slice(0,1)}));
  a.queue('/api/add',json({added:true}));
  a.queue('/api/cds',json(albums));
  assert.equal(await a.run("_onLiveHit('0074643811224')"),true);
  await flush();await flush();await flush();
  assert.match(a.message,/Added First — One from its barcode/);
});

test('recommendations forward optional mood focus and clear-recommended reports count',async()=>{
  const a=await app();
  a.nodes.get('recfocus').value='90s shoegaze';
  a.queue('/api/recommend',json({added:5}));
  a.queue('/api/cds',json(albums));
  await a.run('rec()');
  const recCall=a.calls.find(c=>c.path==='/api/recommend');
  assert.deepEqual(JSON.parse(recCall.options.body),{focus:'90s shoegaze'});
  assert.equal(a.nodes.get('recfocus').value,'');
  a.queue('/api/clear-recommended',json({ok:1,cleared:5}));
  a.queue('/api/cds',json(albums));
  await a.run('clearRecs()');
  assert.match(a.message,/Cleared 5 recommendations/);
});

test('tracklist renders song lengths, multi-disc headers, album length, search, sort, and fetch action',async()=>{
  const richAlbums=[
    {id:1,artist:'Pink Floyd',album:'The Wall',status:'owned',year:1979,genre:'Rock',tracks:3,
      length_ms:4_200_000,
      tracklist:[
        {disc:1,number:1,title:'In the Flesh?',length_ms:199_000},
        {disc:1,number:2,title:'The Thin Ice',length_ms:147_000},
        {disc:2,number:1,title:'Hey You',length_ms:280_000},
      ]},
    {id:2,artist:'Short Band',album:'Quick EP',status:'owned',year:2020,genre:'Indie',tracks:null,
      length_ms:null,tracklist:null},
  ];
  const a=await app({initial:json(richAlbums)});
  assert.equal(a.run('fmtDuration(199000)'),'3:19');
  assert.equal(a.run('fmtDuration(4200000)'),'1:10:00');
  // Cover card includes formatted album length
  assert.match(a.nodes.get('list').innerHTML,/1:10:00/);
  // Detail drawer renders disc headers, track lengths, Length metadata tile, and Album length total
  a.run('select(1,true)');
  const detail=a.nodes.get('detail').innerHTML;
  assert.match(detail,/Disc 1/);
  assert.match(detail,/Disc 2/);
  assert.match(detail,/In the Flesh\?/);
  assert.match(detail,/3:19/);
  assert.match(detail,/4:40/);
  assert.match(detail,/Album length<\/span><strong>1:10:00<\/strong>/);
  assert.match(detail,/<dt>Length<\/dt><dd>1:10:00<\/dd>/);
  // Search matches track title
  a.nodes.get('filter').value='Thin Ice';
  assert.equal(a.run('visible().length'),1);
  assert.equal(a.run('visible()[0].id'),1);
  a.nodes.get('filter').value='';
  // Sort by length places longer album first
  a.run("sortBy='length'");
  assert.deepEqual(a.run('visible().map(r=>r.id)'),[1,2]);
  // Album without tracklist shows Fetch tracklist button and handles found/not-found/error
  a.run('select(2,true)');
  assert.match(a.nodes.get('detail').innerHTML,/Fetch tracklist/);
  a.queue('/api/tracklist',json({ok:1,found:false,tracklist:[],length_ms:null}));
  await a.run('fetchTracks(2)');
  assert.equal(a.kind,'warning');
  assert.match(a.message,/No tracklist found/);
  a.queue('/api/tracklist',json({ok:1,found:true,tracks:4,length_ms:900_000,tracklist:[]}));
  a.queue('/api/cds',json(richAlbums));
  await a.run('fetchTracks(2)');
  assert.equal(a.kind,'success');
  assert.match(a.message,/Tracklist saved: 4 tracks \(15:00\)/);
  // Inline edit forwards tracklist_text when present
  a.queue('/api/edit',json({ok:true}));
  a.queue('/api/cds',json(richAlbums));
  await a.run("saveEdit({preventDefault(){},target:{elements:{artist:{value:'Short Band'},album:{value:'Quick EP'},year:{value:'2020'},tracks:{value:''},genre:{value:'Indie'},notes:{value:''},tracklist:{value:'1. Intro - 1:30'}}}},2)");
  const editCall=a.calls.find(c=>c.path==='/api/edit');
  assert.equal(JSON.parse(editCall.options.body).tracklist_text,'1. Intro - 1:30');
});
