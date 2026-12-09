import ContentIcon from '../ContentIcon'
import { useEffect, useRef, useState } from 'react'
import { ReactFlow, ReactFlowProvider, Background, Controls, Handle, Position, useReactFlow, type Node, type Edge, type NodeProps, BaseEdge, type EdgeProps } from '@xyflow/react'
import '@xyflow/react/dist/style.css'
import { visibleKeys, type Session } from '../../utils/graphSession'
import { NODE_SIZE, INITIAL_ZOOM, edgeEndpoints } from '../../utils/graphLayout'
import { typeLabels } from '../../utils/contentDisplay'
import './InitialGraph.css'

type CircleData = {label:string; subtitle:string; kind:string; active:boolean; root:boolean; terminal:boolean;onInfo?:()=>void}
type CircleNode = Node<CircleData,'circle'>
const icons:Record<string,string>={movie:'▣',tv:'▤',book:'▥',PERSON:'person',GENRE:'◇',WORK:'▧',CONCEPT:'◇',ERA:'◷',TOPIC:'✦',KEYWORD:'✦',PLACE:'⌖',TIME_PERIOD:'◷',EVENT:'◷',ORGANIZATION:'▦'}
function Circle({data}:NodeProps<CircleNode>){
  return <div className={`circle-node ${data.active?'active':''} ${data.root?'root':''}`} data-kind={data.kind} title={`${data.label} · ${data.subtitle}${data.terminal?' · 더 이상 확장할 수 없습니다.':''}`}>
    <Handle type="target" position={Position.Right} id="right" className="circle-handle"/>
    <Handle type="target" position={Position.Left} id="left" className="circle-handle"/>
    <Handle type="source" position={Position.Left} id="left" className="circle-handle"/>
    <Handle type="source" position={Position.Right} id="right" className="circle-handle"/>
    <span className="circle-icon" aria-hidden="true">{data.kind==='PERSON'?<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8"><circle cx="12" cy="7" r="4"/><path d="M4 22v-3a8 8 0 0 1 16 0v3"/></svg>:data.kind==='movie'||data.kind==='tv'||data.kind==='book'?<ContentIcon kind={data.kind}/>:icons[data.kind]??'◇'}</span>
    <strong>{data.label}</strong>{data.active&&data.onInfo&&<button type="button" className="node-info nodrag nopan" aria-label={`${data.label} 상세 정보`} title="상세 정보" onPointerDown={event=>event.stopPropagation()} onDoubleClick={event=>event.stopPropagation()} onClick={event=>{event.stopPropagation();data.onInfo?.()}}>i</button>}
  </div>
}
const nodeTypes={circle:Circle}
type RadialEdge=Edge<{points:ReturnType<typeof edgeEndpoints>},'radial'>
function Radial({id,data,label,style,interactionWidth}:EdgeProps<RadialEdge>){
  if(!data)return null
  const {sx,sy,tx,ty}=data.points
  const x=(sx+tx)/2,y=(sy+ty)/2
  let angle=Math.atan2(ty-sy,tx-sx)*180/Math.PI
  if(angle>90)angle-=180
  if(angle< -90)angle+=180
  return <><BaseEdge id={id} path={`M ${sx} ${sy} L ${tx} ${ty}`} style={style} interactionWidth={interactionWidth}/>{label&&<text transform={`translate(${x} ${y}) rotate(${angle})`} y={17} textAnchor="middle" fontSize={18} fontWeight={style?.strokeWidth===3?700:400} fill={style?.strokeWidth===3?'var(--edge-label-active)':'var(--edge-label)'} stroke="var(--canvas)" strokeWidth={3} paintOrder="stroke" pointerEvents="none">{label}</text>}</>
}
const edgeTypes={radial:Radial}
type Props={showLabels:boolean;focusRequest:{key:string;serial:number};session:Session;onSelect:(key:string)=>void;onPaneClick:()=>void;onInfo:(key:string)=>void}
function Graph({showLabels,focusRequest,session,onSelect,onPaneClick,onInfo}:Props){
  const canvas=useRef<HTMLDivElement>(null)
  const {setViewport,getViewport,setCenter}=useReactFlow()
  const [hover,setHover]=useState<string|null>(null)
  useEffect(()=>{
    const element=canvas.current
    if(!element)return
    let previous:{width:number;height:number}|null=null
    const observer=new ResizeObserver(()=>{
      const {width,height}=element.getBoundingClientRect()
      if(!width||!height)return
      if(previous===null){void setViewport({x:width/2-NODE_SIZE*INITIAL_ZOOM/2,y:height/2-NODE_SIZE*INITIAL_ZOOM/2,zoom:INITIAL_ZOOM})}
      else {const v=getViewport();void setViewport({x:v.x+(width-previous.width)/2,y:v.y+(height-previous.height)/2,zoom:v.zoom})}
      previous={width,height}
    })
    observer.observe(element)
    return ()=>observer.disconnect()
  },[setViewport,getViewport])
  const lastFocus=useRef(0)
  const focusNode=session.nodes[focusRequest.key]
  const fx=focusNode?.x,fy=focusNode?.y
  useEffect(()=>{
    if(focusRequest.serial===lastFocus.current||fx===undefined||fy===undefined)return
    lastFocus.current=focusRequest.serial
    void setCenter(fx+NODE_SIZE/2,fy+NODE_SIZE/2,{zoom:getViewport().zoom,duration:350})
  },[focusRequest.serial,fx,fy,setCenter,getViewport])
  const visible=visibleKeys(session), activeKey=session.active.nodes.at(-1)
  const nodes:CircleNode[]=Object.entries(session.nodes).filter(([key])=>visible.has(key)).map(([key,n])=>{
    const incoming=session.edges.find(e=>e.target===key&&e.source===session.active.nodes[session.active.nodes.indexOf(key)-1])
    return {id:key,type:'circle',position:{x:n.x,y:n.y},data:{label:n.node.label,subtitle:key===session.root&&n.node.kind==='content'?typeLabels[n.node.content_type]:incoming?.label??n.subtitle,kind:n.node.kind==='content'?n.node.content_type:n.node.kind==='entity'?n.node.entity_type:n.node.kind.toUpperCase(),active:activeKey===key,root:key===session.root,terminal:n.terminal,onInfo:n.node.kind==='content'?()=>onInfo(key):undefined},draggable:false}
  })
  const edges:Edge[]=session.edges.filter(e=>visible.has(e.source)&&visible.has(e.target)&&!session.collapsed.includes(e.source)).flatMap(e=>{
    const sourceNode=session.nodes[e.source],targetNode=session.nodes[e.target]
    if(!sourceNode||!targetNode)return []
    const side=(session.nodes[e.target]?.x??0)<(session.nodes[e.source]?.x??0)?'left':'right'
    const index=session.active.nodes.indexOf(e.source), active=index>=0&&session.active.nodes[index+1]===e.target
    return {id:e.id,source:e.source,target:e.target,sourceHandle:side,targetHandle:side==='left'?'right':'left',type:'radial',data:{points:edgeEndpoints(sourceNode,targetNode)},label:showLabels||hover===e.id?e.label:undefined,ariaLabel:e.label,interactionWidth:24,labelStyle:{fontSize:18},labelBgPadding:[8,5],style:{stroke:active?'var(--edge-active)':'var(--edge)',strokeWidth:active?3:2}}
  })
  return <div className="graph-canvas" ref={canvas}><ReactFlow nodes={nodes} edges={edges} nodeTypes={nodeTypes} edgeTypes={edgeTypes} onNodeClick={(_,node)=>onSelect(node.id)} onPaneClick={onPaneClick} onEdgeMouseEnter={(_,edge)=>setHover(edge.id)} onEdgeMouseLeave={()=>setHover(null)} nodesConnectable={false} nodesDraggable={false} elementsSelectable={false} zoomOnDoubleClick={false} minZoom={.2} maxZoom={2}><Background color="var(--dot)"/><Controls showInteractive={false}/></ReactFlow></div>
}
export default function InitialGraph(props:Props){return <ReactFlowProvider><Graph {...props}/></ReactFlowProvider>}
