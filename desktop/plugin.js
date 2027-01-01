import {host, useValue, Button as UiButton, ROUTES_AREA, SIDEBAR_NAV_AREA, PALETTE_AREA} from '@hermes/plugin-sdk'
import {createElement as h, useEffect, useRef, useState} from 'react'

const path = '/conversation-importer'
const border = '1px solid var(--ui-stroke-secondary)'
const muted = {fontSize:13,color:'var(--ui-text-secondary)'}
const row = {display:'flex',alignItems:'center',flexWrap:'wrap',gap:10}
const card = {border,borderRadius:12,padding:'18px 20px',margin:'18px 0'}
const big = {fontSize:24,fontWeight:600,lineHeight:1.25,margin:'0 0 6px'}
const num = n=>(n||0).toLocaleString()
const size = n=>n>=1048576?`${Math.round(n/1048576)} MB`:`${Math.ceil((n||0)/1024)} KB`
const plural = (n,one,many)=>`${num(n)} ${n===1?one:many}`
const month = t=>new Date(1000*t).toLocaleDateString(undefined,{month:'short',year:'numeric'})
const NAMES = {chatgpt:'ChatGPT',claude:'Claude','codex-cloud':'Codex Cloud'}
const STATUS = {new:'New',existing:'Already in Hermes',unrecorded:'Already in Hermes',legacy:'Already in Hermes',changed:'Newer version here',older:'Hermes has a newer version',duplicate:'Duplicate copy',oversized:'Too large'}

function Button({label,onClick,disabled=false,primary=false}){
  return h(UiButton,{type:'button',variant:primary?'default':'outline',onClick,disabled,style:{padding:'9px 16px',fontSize:13}},label)
}
function Bar({value}){
  const known=typeof value==='number'
  return h('div',{role:'progressbar','aria-valuemin':0,'aria-valuemax':100,'aria-valuenow':known?Math.round(100*value):undefined,
    style:{height:6,borderRadius:3,background:'var(--ui-stroke-secondary)',overflow:'hidden',margin:'10px 0 4px'}},
    h('div',{style:{height:'100%',borderRadius:3,background:'var(--ui-accent)',width:known?`${Math.max(2,Math.round(100*value))}%`:'35%',
      transition:'width .4s ease',opacity:known?1:.6}}))
}
function Steps({steps,current,progress}){
  const at=steps.findIndex(s=>s.id===current)
  return h('div',{style:card,role:'status'},steps.map((s,i)=>{
    const state=i<at?'done':i===at?'now':'next'
    const p=state==='now'&&progress&&progress.total?progress.done/progress.total:null
    return h('div',{key:s.id,style:{padding:'8px 0',opacity:state==='next'?.45:1}},
      h('div',{style:{...row,justifyContent:'space-between'}},
        h('span',{style:{fontWeight:state==='now'?600:400}},(state==='done'?'✓  ':state==='now'?'●  ':'○  ')+s.label),
        state==='now'&&progress&&progress.total?h('span',{style:muted},`${num(progress.done)} of ${num(progress.total)}`):
        state==='now'&&progress&&progress.done?h('span',{style:muted},num(progress.done)):null),
      state==='now'&&h(Bar,{value:p}))
  }))
}
function Details({summary,children}){
  return h('details',{style:{borderTop:border,padding:'12px 0'}},h('summary',{style:{cursor:'pointer',fontWeight:550}},summary),h('div',{style:{paddingTop:8}},children))
}

function cloudSummary(c,done=false){
  const total=(c.cloud_export||0)+(c.cloud_turn||0)+(c.cloud_inferred||0)+(c.cloud_undated||0)
  if(!total && (done||!c['codex-cloud'])) return null
  const details=[
    c.cloud_export&&plural(c.cloud_export,'date supplied','dates supplied'),
    c.cloud_turn&&plural(c.cloud_turn,'date based on a later turn','dates based on later turns'),
    c.cloud_inferred&&plural(c.cloud_inferred,'date inferred from IDs','dates inferred from IDs'),
    `${num(c.cloud_undated??c.undated)} undated`,
  ].filter(Boolean).join(' · ')
  return h('div',{style:card},
    h('strong',{},plural(total||c['codex-cloud'],'Codex Cloud task','Codex Cloud tasks')+(done?' saved':' in this export')),
    h('div',{},details),
    !!(c.cloud_undated??c.undated)&&h('div',{},'Undated tasks sort by import time.'),
    !!c.repairs&&h('div',{},`Choose Update to correct dates and titles on ${num(c.repairs)} previously undated ${c.repairs===1?'task':'tasks'}. Edited or continued chats stay untouched.`),
    !!c.repaired&&h('div',{},`Corrected dates and titles: ${num(c.repaired)}.`),
    !done&&h('div',{style:muted},'Tasks can contain source code and diffs.'))
}

function App({ctx}){
  const [file,setFile]=useState(null), [job,setJob]=useState(null), [view,setView]=useState('pick')
  const [sent,setSent]=useState(0), [error,setError]=useState('')
  const [files,setFiles]=useState(false), [memory,setMemory]=useState(false), [update,setUpdate]=useState(false)
  const [list,setList]=useState(null), [page,setPage]=useState(0)
  const key=useRef(''), alive=useRef(true), locked=useRef(false), picker=useRef(null)
  useEffect(()=>{alive.current=true;return ()=>{alive.current=false}},[])
  const post=(action,body={})=>{
    if(!alive.current)throw Error()
    return ctx.rest('/batch',{method:'POST',body:{action,key:key.current,...body},timeoutMs:60000})
  }
  async function task(fn){
    if(locked.current)return
    locked.current=true;setError('')
    try{await fn()}catch{if(alive.current)setError('Lost contact with Hermes. Nothing is lost: check again in a moment.')}
    finally{locked.current=false}
  }
  async function watch(){
    while(alive.current){
      const r=await post('status',{page:0})
      setJob(r)
      if(r.state==='scanning'||r.state==='writing'){await new Promise(resolve=>setTimeout(resolve,700));continue}
      setList(r.rows?{rows:r.rows,more:r.more}:null);setPage(0)
      setView(r.state==='ready'?'review':r.state==='done'?'done':'failed')
      return
    }
  }
  async function upload(){
    setView('upload');setSent(0)
    key.current=(await post('start',{size:file.size})).key
    let offset=0
    while(offset<file.size){
      const bytes=new Uint8Array(await file.slice(offset,offset+393216).arrayBuffer())
      let raw=''
      for(let i=0;i<bytes.length;i+=8192)raw+=String.fromCharCode(...bytes.subarray(i,i+8192))
      const r=await post('chunk',{offset,data:btoa(raw)})
      if(r.offset!==offset+bytes.length)throw Error()
      offset=r.offset;setSent(offset/file.size)
    }
    await post('preview');setJob({state:'scanning'});setView('scan');await watch()
  }
  async function commit(){
    // confirm and retain keep this page working against a 0.2 server half.
    await post('commit',{approval:job.approval,confirm:'IMPORT',memory,retain:memory?'SEND':'',files:files&&canFiles,update:update&&changed>0})
    setJob({...job,state:'writing',progress:{step:'backup'}});setView('write');await watch()
  }
  async function browse(p){const r=await post('status',{page:p});setList({rows:r.rows||[],more:r.more});setPage(p)}
  async function reset(){
    if(key.current)try{await post('discard')}catch{}
    key.current='';setJob(null);setFile(null);setList(null);setPage(0);setMemory(false);setFiles(false);setUpdate(false);setError('');setView('pick')
  }

  const c=job?.counts||{}, r=job?.result||{}, progress=job?.progress
  const canFiles=!!c.files_present, fresh=c.new||0, here=(c.existing||0)+(c.unrecorded||0)+(c.legacy||0)+(c.older||0)
  const changed=c.changed||0, renew=update&&changed>0
  const withFiles=files&&canFiles, go=fresh>0||(c.unrecorded||0)>0||withFiles||renew
  const sources=['chatgpt','claude','codex-cloud'].filter(k=>c['new_'+k]).map(k=>`${num(c['new_'+k])} from ${NAMES[k]}`)
  const left=[
    c.duplicate&&`${plural(c.duplicate,'copy','copies')} of a conversation that add nothing new`,
    c.group_chats&&`${plural(c.group_chats,'group chat','group chats')}: not supported yet`,
    c.oversized&&`${plural(c.oversized,'conversation','conversations')} too large for one Hermes session`,
    c.older&&`${plural(c.older,'conversation','conversations')} where Hermes already has a newer version than this export: left as ${c.older===1?'it is':'they are'}`,
    !renew&&changed&&`${plural(changed,'conversation','conversations')} available to update: your Hermes copy is kept unless you choose to update`,
    c.files_missing&&`${plural(c.files_missing,'attachment','attachments')} that the export refers to but does not contain`,
    c.files_unreferenced&&`${plural(c.files_unreferenced,'file','files')} in the ZIP that no conversation uses, such as your ChatGPT library`,
    !withFiles&&canFiles&&`${plural(c.files_present,'attachment file','attachment files')}, because you chose not to include them`,
  ].filter(Boolean)
  const steps=[{id:'backup',label:'Backing up your Hermes history'},
    withFiles&&{id:'files',label:'Copying pictures and files'},
    {id:'sessions',label:fresh&&renew?'Adding and updating conversations':fresh?'Adding conversations':'Updating conversations'},
    memory&&{id:'memory',label:'Sending to Hindsight'}].filter(Boolean)
  const added=r.added||0
  const check=(checked,change,title,note)=>h('label',{style:{display:'flex',gap:12,padding:'10px 0',cursor:'pointer',alignItems:'flex-start'}},
    h('input',{type:'checkbox',checked,onChange:e=>change(e.target.checked),style:{marginTop:5}}),
    h('span',{},h('span',{style:{fontWeight:550}},title),h('span',{style:{...muted,display:'block'}},note)))

  return h('main',{style:{height:'100%',overflowY:'auto'}},h('div',{style:{maxWidth:680,margin:'0 auto',padding:'40px 5% 64px',lineHeight:1.6}},
    h('div',{style:{...muted,marginBottom:22}},'Conversation Importer'),

    view==='pick'&&h('section',{},
      h('h1',{style:big},'Bring your ChatGPT and Claude history into Hermes'),
      h('p',{style:muted},'Search your conversations in Hermes. Review dates before importing.'),
      h('div',{style:{...card,borderStyle:'dashed',textAlign:'center',padding:'32px 20px'},
        onDragOver:e=>e.preventDefault(),onDrop:e=>{e.preventDefault();const f=e.dataTransfer.files[0];if(f&&/\.zip$/i.test(f.name))setFile(f)}},
        h('input',{ref:picker,type:'file',accept:'.zip',style:{display:'none'},'aria-label':'Export ZIP',onChange:e=>setFile(e.target.files[0]||null)}),
        file?h('div',{},h('div',{style:{fontWeight:600,overflowWrap:'anywhere'}},file.name),h('div',{style:{...muted,marginBottom:14}},size(file.size)),
            h('div',{style:{...row,justifyContent:'center'}},h(Button,{label:'Continue',primary:true,onClick:()=>task(upload)}),h(Button,{label:'Choose another',onClick:()=>picker.current.click()}))):
          h('div',{},h('div',{style:{marginBottom:14}},'Drop your export ZIP here'),h(Button,{label:'Choose export ZIP',primary:true,onClick:()=>picker.current.click()}))),
      h('p',{style:muted},'Export from ChatGPT (Settings, Data controls, Export) or Claude (Settings, Privacy, Export data), then use the ZIP they email you. It is sent to your own Hermes server, not to a model. Nothing is imported until you confirm on the next screen.')),

    view==='upload'&&h('section',{role:'status'},h('h1',{style:big},'Sending your export to Hermes'),
      h('p',{style:muted},`${size(sent*(file?.size||0))} of ${size(file?.size)} · keep this page open`),h(Bar,{value:sent})),

    view==='scan'&&h('section',{role:'status'},h('h1',{style:big},'Reading your conversations'),
      h('p',{style:muted},progress?.step==='compare'?'Checking which ones are already in Hermes':progress?.done?`${num(progress.done)} found so far`:'Opening the export'),
      h(Bar,{value:progress?.step==='compare'&&progress.total?progress.done/progress.total:null})),

    view==='review'&&h('section',{},
      h('h1',{style:big},fresh?`${plural(fresh,'conversation','conversations')} ready to import`:changed?`${plural(changed,'conversation','conversations')} ready to update`:withFiles?'These conversations are already in Hermes':'Everything here is already in Hermes'),
      h('p',{style:muted},[
        fresh&&sources.join(' · '),
        fresh&&c.first&&(month(c.first)===month(c.last)?month(c.first):`${month(c.first)} to ${month(c.last)}`),
        c.new_branches&&`includes ${plural(c.new_branches,'alternate version','alternate versions')} from edited or regenerated chats`,
        here&&`${num(here)} already in Hermes${fresh?' will be skipped':''}`,
      ].filter(Boolean).join(' · ')),
      cloudSummary(c),
      (go||canFiles||changed>0)&&h('div',{style:card},
        changed>0&&check(update,setUpdate,`Update ${plural(changed,'conversation','conversations')} already in Hermes`,
          'Replaces your Hermes copy with the version in this export. Any chat you have continued in Hermes is left as it is.'),
        canFiles&&check(files,setFiles,`Include ${plural(c.files_present,'picture and file','pictures and files')} (${size(c.files_bytes)})`,
          fresh?'They appear in the chats they were sent in.':'They will be added to the chats they were sent in.'),
        fresh>0&&check(memory,setMemory,'Add to Hindsight memory','Sends the text of new ChatGPT and Claude chats to your local Hindsight, which may use its own model providers. This cannot be undone from here.'),
        h('div',{style:{...row,paddingTop:10}},
          h(Button,{label:fresh?`Import ${plural(fresh,'conversation','conversations')}`:renew?`Update ${plural(changed,'conversation','conversations')}`:withFiles?'Add pictures and files':'Finish',primary:true,disabled:!go,onClick:()=>task(commit)}),
          h(Button,{label:'Cancel',onClick:()=>task(reset)})),
        h('p',{style:{...muted,margin:'12px 0 0'}},'Your Hermes history is backed up first. Nothing already in Hermes is removed.')),
      !go&&!canFiles&&!changed&&h('div',{style:row},h(Button,{label:'Done',primary:true,onClick:()=>task(reset)})),
      !!left.length&&h(Details,{summary:`What will not come across (${left.length})`},
        h('ul',{style:{margin:0,paddingLeft:20}},left.map((text,i)=>h('li',{key:i},text))),
        h('p',{style:muted},'Keep the ZIP if you need any of these.')),
      list&&h(Details,{summary:'Browse the conversations in this export'},
        h('div',{style:{maxHeight:320,overflowY:'auto'}},list.rows.map(([status,title,source,t],i)=>h('div',{key:i,style:{padding:'6px 0',overflowWrap:'anywhere'}},
          h('div',{},title),h('div',{style:muted},`${STATUS[status]||status} · ${NAMES[source]||source} · ${source==='codex-cloud'&&title.startsWith('[Undated] ')?'Date unavailable':new Date(1000*t).toLocaleDateString()}`)))),
        h('div',{style:{...row,paddingTop:10}},h(Button,{label:'Newer',disabled:!page,onClick:()=>task(()=>browse(page-1))}),h(Button,{label:'Older',disabled:!list.more,onClick:()=>task(()=>browse(page+1))})))),

    view==='write'&&h('section',{},h('h1',{style:big},fresh?`Importing ${plural(fresh,'conversation','conversations')}`:renew?`Updating ${plural(changed,'conversation','conversations')}`:'Adding pictures and files'),
      h('p',{style:muted},'This usually takes a minute or two. Keep this page open.'),
      h(Steps,{steps,current:progress?.step||'backup',progress})),

    view==='done'&&h('section',{},
      h('div',{style:{fontSize:34,lineHeight:1,color:'var(--ui-accent)',marginBottom:10}},'✓'),
      h('h1',{style:big},added?`${plural(added,'conversation','conversations')} imported`:r.updated?`${plural(r.updated,'conversation','conversations')} updated`:r.attached?'Pictures and files added':r.repair_skipped?'No dates changed':'All up to date'),
      h('p',{},added?(c.first?`Your history from ${month(c.first)} to ${month(c.last)} is now in Hermes. `:'')+'You can find imported chats in search.':'Your imported chats are unchanged apart from what is listed below.'),
      cloudSummary(r,true),
      h('div',{style:card},[
        r.repair_skipped&&`Left unchanged: ${num(r.repair_skipped)} Codex Cloud tasks could not be safely matched to their original imports.`,
        added&&'✓  '+`${plural(added,'conversation','conversations')} added and checked against the export`,
        added&&r.updated&&'✓  '+`${plural(r.updated,'conversation','conversations')} updated to the version in this export`,
        r.files&&'✓  '+`${plural(r.files,'picture and file','pictures and files')} attached to their messages`,
        r.kept&&'–  '+`${plural(r.kept,'conversation','conversations')} left as ${r.kept===1?'it is':'they are'} because you continued ${r.kept===1?'it':'them'} in Hermes`,
        r.submitted&&'✓  '+`${plural(r.submitted,'document','documents')} sent to Hindsight, which processes them in the background`,
        r.files_missing&&'–  '+`${plural(r.files_missing,'attachment was','attachments were')} not in the export, so could not be added`,
        r.unattached&&'–  '+`${plural(r.unattached,'file','files')} left out because the chat has changed since it was imported`,
      ].filter(Boolean).map((text,i)=>h('div',{key:i,style:{padding:'3px 0'}},text)),
        !!r.refused&&h('div',{role:'alert',style:{padding:'3px 0'}},`${plural(r.refused,'conversation was','conversations were')} skipped because you deleted ${r.refused===1?'it':'them'} in Hermes before.`),
        r.memory_error&&h('div',{role:'alert',style:{padding:'3px 0'}},'Hindsight did not accept everything. Your conversations are imported; memory can be retried later.')),
      h('div',{style:row},h(Button,{label:'Import another export',primary:true,onClick:()=>task(reset)})),
      r.backup&&h('p',{style:{...muted,marginTop:18}},`The upload has been cleared from the server. A backup of your history from before this import is kept in conversation-importer/backups (${r.backup}).`)),

    view==='failed'&&h('section',{role:'alert'},
      h('h1',{style:big},job?.state==='invalid'?'This file could not be read':'The import did not finish'),
      h('p',{},job?.state==='invalid'?'It does not look like a ChatGPT or Claude export ZIP. Nothing was imported.':'Some conversations may already be in Hermes. Start again with the same ZIP: anything already imported is skipped.'),
      h('div',{style:row},h(Button,{label:'Start again',primary:true,onClick:()=>task(reset)}))),

    error&&h('div',{role:'alert',style:{...card,borderColor:'var(--ui-accent)'}},h('p',{style:{marginTop:0}},error),
      h('div',{style:row},key.current&&h(Button,{label:'Check again',onClick:()=>task(watch)}),h(Button,{label:'Start again',onClick:()=>task(reset)})))
  ))
}
function Page({ctx}){
  const profile=useValue(host.state.profile),gateway=useValue(host.state.gateway)
  return h(App,{ctx,key:JSON.stringify([profile,gateway])})
}
export default {id:'conversation-importer',name:'Conversation Importer',register(ctx){
  ctx.register({id:'page',area:ROUTES_AREA,data:{path},render:()=>h(Page,{ctx})})
  ctx.register({id:'nav',area:SIDEBAR_NAV_AREA,data:{path,label:'Conversation Importer',codicon:'archive'}})
  ctx.register({id:'open',area:PALETTE_AREA,data:{id:'conversation-importer.open',label:'Import conversations',run:()=>host.navigate(path)}})
}}
