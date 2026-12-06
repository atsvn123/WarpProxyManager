const $=selector=>document.querySelector(selector);
const proxiesEl=$('#proxies');
const createDialog=$('#create-dialog');

function toast(message){const el=$('#toast');el.textContent=message;el.classList.add('show');setTimeout(()=>el.classList.remove('show'),3200)}

async function api(path,options={}){
  let response;
  try{response=await fetch('/api'+path,{...options,headers:{'Content-Type':'application/json',...(options.headers||{})}})}
  catch(error){throw Error(`Không kết nối được tới panel: ${error.message}`)}
  let data;
  try{data=await response.json()}catch{data=null}
  if(!response.ok){const detail=data?.detail;const message=Array.isArray(detail)?detail.map(item=>`${(item.loc||[]).slice(1).join('.')}: ${item.msg}`).join('; '):detail;throw Error(message||`Lỗi HTTP ${response.status}`)}
  return data;
}

function text(tag,value,className){const el=document.createElement(tag);el.textContent=value||'—';if(className)el.className=className;return el}

async function load(){
  try{
    const rows=await api('/proxies');
    $('#connection').textContent='Đã kết nối';$('.connection i').style.background='#27a66d';
    $('#total').textContent=rows.length;$('#running').textContent=rows.filter(row=>row.status==='running').length;$('#ipv6').textContent=rows.filter(row=>row.ipv6).length;
    proxiesEl.replaceChildren();
    if(!rows.length){proxiesEl.append(text('div','Chưa có proxy instance.','empty'));return}
    for(const row of rows){
      const item=document.createElement('article');item.className='proxy';
      const main=document.createElement('div');main.append(text('div',row.name,'proxy-name'),text('div',`${row.status==='running'?'Đang chạy':'Dừng'} · cổng ${row.port}`,`status ${row.status==='running'?'':'stopped'}`));
      const endpoint=document.createElement('div');endpoint.className='endpoint';endpoint.append(text('div',`Endpoint ${row.endpoint}`,'proxy-meta'),text('div',row.ipv6?'IPv6 bật':'IPv4','proxy-meta'));
      const egress=document.createElement('div');egress.className='egress';egress.append(text('div','Chưa kiểm tra','proxy-egress'));
      const actions=document.createElement('div');actions.className='proxy-actions';
      const check=document.createElement('button');check.title='Kiểm tra IP';check.textContent='◎';check.onclick=async()=>{check.disabled=true;try{const result=await api(`/proxies/${row.id}/check`,{method:'POST'});egress.replaceChildren(text('div',`IPv4 ${result.ipv4||'—'} · IPv6 ${result.ipv6||'—'}`,'proxy-egress'),text('div',result.region||(result.ok?'Region chưa rõ':'Không kết nối được'),'proxy-meta'))}catch(error){toast(error.message)}finally{check.disabled=false}};
      const rotate=document.createElement('button');rotate.title='Rotate endpoint';rotate.textContent='↻';rotate.onclick=async()=>{rotate.disabled=true;try{await api(`/proxies/${row.id}/rotate`,{method:'POST'});toast('Đã đổi endpoint và khởi động lại');await load()}catch(error){toast(error.message)}finally{rotate.disabled=false}};
      const copy=document.createElement('button');copy.title='Sao chép SOCKS5 URL';copy.textContent='⧉';copy.onclick=()=>navigator.clipboard.writeText(row.connect).then(()=>toast('Đã sao chép SOCKS5 URL')).catch(error=>toast(`Không sao chép được: ${error.message}`));
      const remove=document.createElement('button');remove.title='Xóa proxy';remove.textContent='×';remove.onclick=async()=>{if(confirm(`Xóa ${row.name} và dữ liệu tunnel?`)){try{await api(`/proxies/${row.id}`,{method:'DELETE'});await load()}catch(error){toast(error.message)}}};
      actions.append(check,rotate,copy,remove);item.append(main,endpoint,egress,actions);proxiesEl.append(item);
    }
  }catch(error){$('#connection').textContent='Lỗi kết nối';$('.connection i').style.background='#ce6459';proxiesEl.replaceChildren(text('div',error.message,'empty'));toast(error.message)}
}

$('#new').onclick=()=>createDialog.showModal();
document.querySelectorAll('.close').forEach(button=>button.onclick=()=>createDialog.close());
$('#refresh').onclick=load;
$('#create-form').onsubmit=async event=>{event.preventDefault();const form=new FormData(event.currentTarget);const body={name:form.get('name'),port:Number(form.get('port')),ipv6:form.has('ipv6')};if(form.get('endpoint'))body.endpoint=form.get('endpoint');const submit=event.currentTarget.querySelector('[type=submit],button:not([type])');submit.disabled=true;try{await api('/proxies',{method:'POST',body:JSON.stringify(body)});createDialog.close();event.currentTarget.reset();toast('Đã tạo proxy');await load()}catch(error){toast(error.message)}finally{submit.disabled=false}};

async function init(){try{const endpoints=await api('/config');for(const endpoint of endpoints){const option=document.createElement('option');option.value=endpoint;option.textContent=endpoint;$('#endpoint').append(option)}}catch(error){toast(error.message)}await load()}
init();
