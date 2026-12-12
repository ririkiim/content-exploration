export const NODE_SIZE = 216
export const INITIAL_ZOOM = 0.55
export function relationLabel(relations: readonly {role_label:string}[]) {const labels=[...new Set(relations.map(r=>r.role_label.trim()).filter(Boolean))]; if(labels.length>1 && labels.every(x=>x.endsWith(" 작품"))) return labels.map(x=>x.slice(0,-3)).join("·")+" 작품"; return labels.join("·")}
export interface LayoutCandidate { key: string; provider: string }
export function initialPositions(candidates: readonly LayoutCandidate[]) {
  const seen = new Set<string>()
  const sides = {left: [] as LayoutCandidate[], right: [] as LayoutCandidate[]}
  for (const candidate of candidates) {
    if (seen.has(candidate.key)) throw new Error('Duplicate candidate key')
    seen.add(candidate.key)
    if (candidate.provider === 'structured') sides.left.push(candidate)
    else if ((candidate.provider === 'context' || candidate.provider === 'contextual')) sides.right.push(candidate)
    else throw new Error('Unknown provider')
  }
  return (['left','right'] as const).flatMap(side => sides[side].map((candidate,index)=>{const angle=(index-(sides[side].length-1)/2)*Math.PI/3;return {key:candidate.key,side,x:Math.round((side==='left'?-1:1)*400*Math.cos(angle)),y:Math.round(400*Math.sin(angle))}}))
}

export type Point={x:number;y:number}
export const NODE_GAP=264
export type LayoutEdge={a:Point;b:Point}
const same=(a:Point,b:Point)=>a.x===b.x&&a.y===b.y
const cross=(a:Point,b:Point,c:Point)=>(b.x-a.x)*(c.y-a.y)-(b.y-a.y)*(c.x-a.x)
function distanceToSegment(p:Point,a:Point,b:Point){
  const dx=b.x-a.x,dy=b.y-a.y
  const t=Math.max(0,Math.min(1,((p.x-a.x)*dx+(p.y-a.y)*dy)/(dx*dx+dy*dy||1)))
  return Math.hypot(p.x-a.x-t*dx,p.y-a.y-t*dy)
}
export function placementCost(parent:Point,p:Point,occupied:readonly Point[],edges:readonly LayoutEdge[]){
  if(occupied.some(n=>Math.hypot(n.x-p.x,n.y-p.y)<NODE_GAP))return Infinity
  const clearance=NODE_SIZE/2+18
  let blocked=0,crossings=0
  for(const n of occupied)if(!same(n,parent)&&distanceToSegment(n,parent,p)<clearance)blocked++
  for(const {a,b} of edges){
    if(distanceToSegment(p,a,b)<clearance)blocked++
    const shared=same(parent,a)?b:same(parent,b)?a:null
    if(shared){
      const dx=p.x-parent.x,dy=p.y-parent.y,ex=shared.x-parent.x,ey=shared.y-parent.y
      const cosine=(dx*ex+dy*ey)/(Math.hypot(dx,dy)*Math.hypot(ex,ey)||1)
      if(cosine>Math.cos(Math.PI/15))blocked++
    }else{
      if(cross(parent,p,a)*cross(parent,p,b)<0&&cross(a,b,parent)*cross(a,b,p)<0)crossings++
      else if(distanceToSegment(a,parent,p)<1||distanceToSegment(b,parent,p)<1||distanceToSegment(parent,a,b)<1)blocked++
    }
  }
  return blocked*10000+crossings
}
// Prefer unobstructed edges, then fewer crossings; keep existing positions fixed.
// Bounded collision search, with a spacing-only fallback for saturated graphs.
export function radialPosition(parent:Point, occupied:readonly Point[], preferredAngle=0, edges:readonly LayoutEdge[]=[], preferredPoint?:Point):Point {
  let best:Point|undefined,bestCost=Infinity
  const consider=(p:Point)=>{
    const cost=placementCost(parent,p,occupied,edges)
    if(cost<bestCost){best=p;bestCost=cost}
    return cost===0
  }
  if(preferredPoint&&consider(preferredPoint))return preferredPoint
  for(let ring=1;ring<=8;ring++){
    const radius=400+(ring-1)*NODE_GAP
    const count=Math.max(24,Math.ceil(2*Math.PI*radius/80))
    for(let i=0;i<count;i++){
      const offset=i===0?0:Math.ceil(i/2)*(i%2?1:-1)
      const angle=preferredAngle+offset*2*Math.PI/count
      const p={x:parent.x+Math.round(radius*Math.cos(angle)),y:parent.y+Math.round(radius*Math.sin(angle))}
      if(consider(p))return p
    }
    if(best&&bestCost<10000&&ring>=3)return best
  }
  if(best)return best
  // Outside the occupied bounding box, spacing is guaranteed.
  return {x:Math.max(parent.x,...occupied.map(n=>n.x))+NODE_GAP,y:parent.y}
}
export function edgeEndpoints(a:Point,b:Point){
  const dx=b.x-a.x,dy=b.y-a.y,length=Math.hypot(dx,dy)||1
  const r=NODE_SIZE/2,ux=dx/length,uy=dy/length
  return {sx:a.x+r+r*ux,sy:a.y+r+r*uy,tx:b.x+r-r*ux,ty:b.y+r-r*uy}
}
