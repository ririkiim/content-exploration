const assert=require('node:assert/strict');const path=require('node:path');const {initialPositions,relationLabel,NODE_SIZE,INITIAL_ZOOM,radialPosition,edgeEndpoints}=require(path.join(process.argv[2],'graphLayout.js'));
assert.deepEqual(initialPositions([]),[]);
const a=initialPositions([{key:'a',provider:'structured'},{key:'b',provider:'structured'},{key:'c',provider:'structured'}]);assert.deepEqual(a.map(x=>[x.x,x.y]),[[-200,-346],[-400,0],[-200,346]]);
const b=initialPositions([{key:'a',provider:'context'}]);assert.equal(b[0].x,400);assert.equal(b[0].y,0);
assert.throws(()=>initialPositions([{key:'a',provider:'structured'},{key:'a',provider:'context'}]));assert.throws(()=>initialPositions([{key:'a',provider:'unknown'}]));assert.equal(relationLabel([{role_label:'감독'},{role_label:'각본가'},{role_label:'감독'}]),'감독·각본가');assert.equal(relationLabel([]),'');assert.equal(Math.round(NODE_SIZE*INITIAL_ZOOM),173);assert.ok(a[1].y-a[0].y>NODE_SIZE);console.log('PASS: 9 graph layout checks');

assert.equal(relationLabel([{role_label:'연출 작품'},{role_label:'각본 작품'}]),'연출·각본 작품');
const occupied=[{x:0,y:0}];for(let i=0;i<149;i++){const p=radialPosition(occupied[0],occupied);assert.ok(occupied.every(n=>Math.hypot(n.x-p.x,n.y-p.y)>=264));occupied.push(p)}
assert.ok(occupied.some(p=>p.x<0)&&occupied.some(p=>p.x>0)&&occupied.some(p=>p.y<0)&&occupied.some(p=>p.y>0));
assert.deepEqual(edgeEndpoints({x:0,y:0},{x:0,y:290}),{sx:108,sy:216,tx:108,ty:290});console.log('PASS: radial spacing, full circle, compact labels, edge endpoints');
const {placementCost}=require(path.join(process.argv[2],'graphLayout.js'));
const parent={x:0,y:0}, near={x:-290,y:0}, far={x:-500,y:0};
const segments=[{a:parent,b:near}];
assert.ok(placementCost(parent,far,[parent,near],segments)>=10000);
const next=radialPosition(parent,[parent,near],Math.PI,segments);
assert.equal(placementCost(parent,next,[parent,near],segments),0);
assert.ok(placementCost(parent,{x:290,y:0},[parent,{x:145,y:200},{x:145,y:-200}],[{a:{x:145,y:200},b:{x:145,y:-200}}])>0);
assert.ok(placementCost(parent,{x:290,y:0},[parent,{x:145,y:200}],[{a:{x:145,y:200},b:{x:145,y:-200}}])>0);
console.log('PASS: obstructed ray, shared edge overlap, crossing detection');
