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
  const [label,setLabel]=useState(''), [file,setFile]=useState(null), [job,setJob]=useState(null)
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
    key.current=(await post('start',{size:file.size,label})).key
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
    await post('commit',{approval:job.approval,confirm,memory,retain:send});setConfirm('');await read()
  }
  async function reset(){
    await post('discard');key.current='';setJob(null);setPage(0);setFile(null);setMemory(false);setSend('');setConfirm('')
  }
  const c=job?.counts||{}, ready=job?.state==='ready', done=job?.state==='done'
  const field=(title,value,change)=>h('input',{style:control,placeholder:title,'aria-label':title,value,onChange:e=>change(e.target.value),disabled:!!busy})
  return h('main',{style:{height:'100%',overflowY:'auto'}},h('div',{style:{maxWidth:780,margin:'0 auto',padding:'32px 5%',lineHeight:1.6}},
    h('div',{style:{...muted,letterSpacing:2}},'HISTORY  /  '+(done?'RECEIPT':ready?'REVIEW':'SOURCE')),
    h('h1',{style:{fontSize:27,fontWeight:600}},'Conversation Importer'),
    !key.current&&!busy&&h('section',{},
      h('p',{},'Choose a ChatGPT or Claude export ZIP. Preview sends the entire archive to the connected Hermes profile, not to a model. Use a trusted, encrypted connection.'),
      h('div',{style:line},h('input',{type:'file',accept:'.zip','aria-label':'Export ZIP',onChange:e=>setFile(e.target.files[0])})),
      h('div',{style:line},field('Account label',label,setLabel),button('Preview archive',()=>task(preview),!file||!/^[a-z0-9][a-z0-9_-]{0,31}$/.test(label),true)),
      h('p',{style:muted},'Use a short alias like personal or work. Reuse it for later exports of the same account. Avoid email addresses.')),
    busy&&h('p',{role:'status',style:line},busy+' Keep this page open.'),
    error&&h('p',{role:'alert'},error),
    ready&&!busy&&h('section',{},
      h('div',{style:line},h('strong',{},label),`ChatGPT ${c.chatgpt||0}  ·  Claude ${c.claude||0}  ·  Alternate branches ${c.branches||0}`),
      h('div',{style:line},...['new','existing','legacy','changed','review','empty'].map(k=>h('span',{key:k,style:control},`${c[k]||0} ${k}`))),
      h('p',{style:muted},'Only new sessions will be written. Legacy imports, changed threads and conflicting copies marked review are left out. Keep the original ZIP for files and variants.'),
      h('div',{style:line},button('Previous',()=>task(()=>read(page-1)),!page),`Page ${page+1}`,button('Next',()=>task(()=>read(page+1)),!job.more)),
      job.rows.map(([status,title,source,t],i)=>h('div',{key:i,style:{borderTop:border,padding:'8px 0',overflowWrap:'anywhere'}},h('span',{style:muted},`${status} · ${source} · ${new Date(1000*t).toLocaleDateString()}`),h('div',{},title))),
      !!c.new&&h('div',{style:{borderTop:border,paddingTop:16}},
        h('p',{},'Hermes will back up the session database before writing. Imported messages become searchable and may be sent to a model if you resume a chat.'),
        h('label',{style:line},h('input',{type:'checkbox',checked:memory,onChange:e=>{setMemory(e.target.checked);setSend('')}}),'Also submit new sessions to local Hindsight'),
        memory&&h('div',{},h('p',{},'Shares full text with the local hermes bank. Its configured providers may process it externally. This cannot be undone by restoring the session backup.'),field('Type SEND',send,setSend)),
        h('div',{style:line},field('Type IMPORT',confirm,setConfirm),button(`Import ${c.new} sessions`,()=>task(commit),!!error||confirm!=='IMPORT'||(memory&&send!=='SEND'),true)))) ,
    done&&h('section',{},h('h2',{},`Verified ${job.result.added} imported sessions`),h('p',{},'Backup: '+job.result.backup),job.result.memory_error&&h('p',{role:'alert'},'Memory submission incomplete. Check local receipts before retrying.'),job.result.submitted&&h('p',{},`${job.result.submitted} memory submissions accepted, processing not verified.`)),
    job?.state==='invalid'&&h('p',{role:'alert'},'Could not prepare this archive. Check the ZIP format and size. No sessions were written.'),
    job?.state==='check'&&h('p',{role:'alert'},'Import not confirmed. Check the profile and backup before retrying.'),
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
