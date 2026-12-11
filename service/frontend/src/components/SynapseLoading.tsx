export function SynapseMark({animated=false}:{animated?:boolean}) {
 return <svg className={`synapse-mark ${animated?'synapse-mark-animated':''}`} viewBox="0 0 100 100" aria-hidden="true"><g fill="none" stroke="currentColor" strokeWidth="2.4" opacity=".65"><path d="M50 50L50 13M50 50L85 35M50 50L78 82M50 50L22 82M50 50L15 35"/></g>{[[50,13],[85,35],[78,82],[22,82],[15,35]].map(([x,y],i)=><circle key={i} className="synapse-satellite" style={{animationDelay:`${i*.22}s`}} cx={x} cy={y} r="6" fill="currentColor"/>)}<circle className="synapse-pulse" cx="50" cy="50" r="19" fill="none" stroke="currentColor" strokeWidth="2"/><circle cx="50" cy="50" r="11" fill="currentColor"/><circle cx="50" cy="50" r="4" fill="var(--surface)"/></svg>
}
export default function SynapseLoading({message,description,compact=false}:{message:string;description?:string;compact?:boolean}){
 return <div className={`synapse-loading ${compact?'synapse-loading-compact':''}`} role="status" aria-live="polite"><SynapseMark animated/><div><strong>{message}</strong>{description&&<small>{description}</small>}</div></div>
}
