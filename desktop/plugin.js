import {host, useValue, ROUTES_AREA, SIDEBAR_NAV_AREA, PALETTE_AREA} from '@hermes/plugin-sdk'
import {createElement as h, useEffect, useRef, useState} from 'react'

const path = '/conversation-importer'
const border = '1px solid var(--ui-stroke-secondary)'
const muted = {fontSize:13,color:'var(--ui-text-secondary)'}
const control = {padding:'10px 14px',border,borderRadius:9,color:'inherit',background:'transparent',minHeight:42}
const line = {display:'flex',alignItems:'center',flexWrap:'wrap',gap:10,margin:'14px 0'}
function button(label, onClick, disabled=false, primary=false){
  return h('button',{type:'button',onClick,disabled,style:{...control,opacity:disabled?.45:1,cursor:disabled?'default':'pointer',fontWeight:550,borderColor:primary?'var(--ui-accent)':undefined}},label)
}
function App({ctx}){
  const [files,setFiles]=useState(false)
  const [file,setFile]=useState(null), [job,setJob]=useState(null)
  const [busy,setBusy]=useState(''), [error,setError]=useState(''), [page,setPage]=useState(0)
  const [confirm,setConfirm]=useState(''), [memory,setMemory]=useState(false), [send,setSend]=useState('')
  const key=useRef(''), alive=useRef(true), locked=useRef(false)
  useEffect(()=>{alive.current=true;return ()=>{alive.current=false}},[])
  const post=(action,body={})=>{
    if(!alive.current)throw Error()
    return ctx.rest('/batch',{method:'POST',body:{action,key:key.current,...body},timeoutMs:60000})
  }
  async function task(fn){
    if(locked.current)return
    locked.current=true;setBusy('Contacting Hermes…');setError('')
    try{await fn()}catch{setError('Request interrupted or rejected. Check status before retrying. Staged files expire after an hour of inactivity.')}
    finally{locked.current=false;setBusy('')}
  }
  async function read(p=0){
    while(alive.current){
      const r=await post('status',{page:p})
      if(!['scanning','writing'].includes(r.state)){setJob(r);setPage(p);return}
      setBusy(r.state==='writing'?'Backing up, importing and verifying…':'Checking conversations and branches…')
      await new Promise(resolve=>setTimeout(resolve,1200))
    }
  }
  async function preview(){
    key.current=(await post('start',{size:file.size})).key
    let offset=0
    while(offset<file.size){
      const bytes=new Uint8Array(await file.slice(offset,offset+393216).arrayBuffer())
      let raw=''
      for(let i=0;i<bytes.length;i+=8192)raw+=String.fromCharCode(...bytes.subarray(i,i+8192))
      const r=await post('chunk',{offset,data:btoa(raw)})
      if(r.offset!==offset+bytes.length)throw Error()
      offset=r.offset;setBusy(`Transferring to your Hermes server · ${Math.round(100*offset/file.size)}%`)
    }
    await post('preview');await read()
  }
  async function commit(){
    await post('commit',{approval:job.approval,confirm,memory,retain:send,files});setConfirm('');await read()
  }
  async function reset(){
    await post('discard');key.current='';setJob(null);setPage(0);setFile(null);setFiles(false);setMemory(false);setSend('');setConfirm('')
  }
  const c=job?.counts||{}, ready=job?.state==='ready', done=job?.state==='done', r=job?.result||{}
  const size=n=>n>=1048576?`${Math.round(n/1048576)} MB`:`${Math.ceil((n||0)/1024)} KB`
  const pending=(c.new||0)+(c.unrecorded||0), canFiles=!!c.files_present, go=pending>0||(files&&canFiles)
  const left=[
    c.group_chats&&`${c.group_chats} group chats (not supported)`,
    c.duplicate&&`${c.duplicate} copies with no additional visible messages or files`,
    c.oversized&&`${c.oversized} conversations above Hermes's size limit for one session`,
    c.changed&&`${c.changed} conversations that changed since they were imported`,
    c.legacy&&`${c.legacy} conversations from an earlier import, left as they are`,
    c.files_missing&&`${c.files_missing} referenced files that are not in this ZIP`,
    c.files_unreferenced&&`${c.files_unreferenced} files in the ZIP that no imported conversation refers to`,
    !files&&c.files_present&&`${c.files_present} attachment files (${size(c.files_bytes)}), unless you tick the box below`,
  ].filter(Boolean)
  const field=(title,value,change)=>h('input',{style:control,placeholder:title,'aria-label':title,value,onChange:e=>change(e.target.value),disabled:!!busy})
  return h('main',{style:{height:'100%',overflowY:'auto'}},h('div',{style:{maxWidth:780,margin:'0 auto',padding:'32px 5%',lineHeight:1.6}},
    h('div',{style:{...muted,letterSpacing:2}},'HISTORY  /  '+(done?'RECEIPT':ready?'REVIEW':'SOURCE')),
    h('h1',{style:{fontSize:27,fontWeight:600}},'Conversation Importer'),
    !key.current&&!busy&&h('section',{},
      h('p',{},'Choose a ChatGPT or Claude export ZIP. Preview sends the entire archive to the connected Hermes profile, not to a model. Use a trusted, encrypted connection.'),
      h('div',{style:line},h('input',{type:'file',accept:'.zip','aria-label':'Export ZIP',onChange:e=>setFile(e.target.files[0])})),
      h('div',{style:line},button('Preview archive',()=>task(preview),!file,true)),
      h('p',{style:muted},'Conversations, alternate branches and Codex Cloud tasks go into the current profile, labelled with their platform. Attachment files are optional. Local CLI logs and group chats are not imported.')),
    busy&&h('p',{role:'status',style:line},busy+' Keep this page open.'),
    error&&h('p',{role:'alert'},error),
    ready&&!busy&&h('section',{},
      h('div',{style:line},`ChatGPT ${c.chatgpt||0}  ·  Claude ${c.claude||0}  ·  Codex Cloud ${c['codex-cloud']||0} (${c.undated||0} undated)  ·  Alternate branches ${c.branches||0}`),
      h('div',{style:line},...['new','existing','unrecorded','legacy','changed','duplicate','oversized','empty'].map(k=>h('span',{key:k,style:control},`${c[k]||0} ${k}`))),
      !!c['codex-cloud']&&h('p',{style:muted},'Codex Cloud tasks can contain source code and diffs. Tasks without a date are titled [Undated] and sorted by import time.'),
      h('p',{},left.length?'Not transferred from this ZIP:':'Everything this plugin reads from the ZIP will be in Hermes after the import.'),
      !!left.length&&h('ul',{},left.map((text,i)=>h('li',{key:i},text))),
      h('p',{style:muted},'Only new sessions are written. Nothing already in Hermes is changed. A chat you deleted in Hermes stays deleted: Hermes refuses to import it again. Keep the ZIP if you need anything listed above.'),
      h('div',{style:line},button('Previous',()=>task(()=>read(page-1)),!page),`Page ${page+1}`,button('Next',()=>task(()=>read(page+1)),!job.more)),
      job.rows.map(([status,title,source,t],i)=>h('div',{key:i,style:{borderTop:border,padding:'8px 0',overflowWrap:'anywhere'}},h('span',{style:muted},`${status} · ${source} · ${new Date(1000*t).toLocaleDateString()}`),h('div',{},title))),
      (pending>0||canFiles)&&h('div',{style:{borderTop:border,paddingTop:16}},
        h('p',{},'The session database is backed up before new sessions are written. Imported messages become searchable and may be sent to a model if you resume a chat.'),
        canFiles&&h('label',{style:line},h('input',{type:'checkbox',checked:files,onChange:e=>setFiles(e.target.checked)}),`Also copy ${c.files_present} attachment files (${size(c.files_bytes)}) into this profile's images and attachments folders`),
        files&&h('p',{style:muted},'Files are copied, never opened or run. In new sessions they are shown with the message they came with. Sessions already in Hermes are not edited; their files are copied and listed in the import manifest.'),
        h('label',{style:line},h('input',{type:'checkbox',checked:memory,onChange:e=>{setMemory(e.target.checked);setSend('')}}),'Also submit new ChatGPT and Claude text to local Hindsight'),
        memory&&h('div',{},h('p',{},'Shares dated conversation text with the local hermes bank. Excludes Codex Cloud, tool records and attachments. Its configured providers may process it externally. This cannot be undone by restoring the session backup.'),field('Type SEND',send,setSend)),
        h('div',{style:line},field('Type IMPORT',confirm,setConfirm),button(c.new?`Import ${c.new} sessions`:files?'Copy files':'Record provenance',()=>task(commit),!!error||!go||confirm!=='IMPORT'||(memory&&send!=='SEND'),true)))) ,
    done&&h('section',{},h('h2',{},`Verified ${r.added} imported sessions`),
      !!r.refused&&h('p',{role:'alert'},`${r.refused} sessions were refused by Hermes and not imported. Chats deleted in Hermes cannot be imported again.`),
      !!r.recorded&&h('p',{},`Recorded provenance for ${r.recorded} sessions that were already here.`),
      !!r.files&&h('p',{},`Stored ${r.files} file references in the images and attachments folders.`+(r.files_missing?` ${r.files_missing} were not in the ZIP.`:'')),
      r.backup&&h('p',{},'Backup: '+r.backup),job.result.memory_error&&h('p',{role:'alert'},'Memory submission incomplete. Check local receipts before retrying.'),job.result.submitted&&h('p',{},`${job.result.submitted} memory submissions accepted, processing not verified.`)),
    job?.state==='invalid'&&h('p',{role:'alert'},'Could not prepare this archive. Check the ZIP format and size. No sessions were written.'),
    job?.state==='check'&&h('p',{role:'alert'},'Import not confirmed. Some sessions may have been written. Preview the ZIP again to see what is already in Hermes before retrying.'),
    key.current&&!busy&&h('div',{style:line},error&&button('Check status',()=>task(()=>read())),button(done?'Clear staging':'Discard staging',()=>task(reset)))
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