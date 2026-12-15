import { useEffect, useMemo, useRef, useState } from 'react';
import { FaCamera, FaDownload, FaEdit, FaFileAlt, FaHistory, FaPlus, FaSave, FaSearch, FaTimes } from 'react-icons/fa';
import { getBrands } from '../services/brandService';
import {
  analyzeSeizurePhotos, createSeizureReport, deleteSeizureFile, downloadSeizureReport, extractPolicePdf, extractSeizureExternalImpact, extractSeizureProductList, getSeizureHistory,
  getSeizureReport, listSeizureReports, reorderSeizureFiles, transitionSeizureReport,
  splitSeizureReportProducts, updateSeizureFile, updateSeizureReport, uploadSeizureDocuments, uploadSeizurePhotos,
} from '../services/seizureReportService';
import './SeizureReports.css';

const blank = {
  report_type: 'ALLANAMIENTO', country: 'Argentina', province: '', city: '', operation_date: '', case_origin: '', action_type: 'Allanamiento',
  client_name: '', brand_id: '', brand_names: [], brand_code: '', client_case_number: '', internal_reference: '', investigator: '', general_notes: '',
  police_agency: '', police_unit: '', court: '', judge: '', prosecution: '', prosecutor: '', court_case_number: '', authorities_notes: '',
  media_impact: 'N/A', political_impact: 'N/A', proposed_fees: 'N/A', currency: 'USD', internal_comments: '',
  background: '', operation_summary: '', targets: [{ establishment_name: '', address: '', city: '', province: '', country: 'Argentina', investigated_party: '' }],
  products: [{ brand_name: '', client_name: '', category: '', description: '', quantity: 0, unit: 'unidades', establishment: '' }],
};
const states = ['BORRADOR','REVISION','APROBACION'];
const GENERAL_PHOTO_SCOPE = '__GENERAL__';
const MEDIA_IMPACT_PHOTO_SCOPE = '__MEDIA_IMPACT__';
const POLITICAL_IMPACT_PHOTO_SCOPE = '__POLITICAL_IMPACT__';
const policeAgencyOptions = ['Policía de la Ciudad de Buenos Aires','Policía Federal Argentina','Policía de la Provincia de Buenos Aires','Gendarmería Nacional Argentina','Prefectura Naval Argentina','Policía de Seguridad Aeroportuaria','Agencia Gubernamental de Control (AGC)'];
const caseOriginOptions = ['Complaint made by CBA International','Ex officio'];
const statusLabel = status => ({BORRADOR:'Borrador',REVISION:'Revisión',APROBACION:'Aprobación'}[status]||status?.replaceAll('_',' '));
const reportDate = value => new Intl.DateTimeFormat('es-AR',{day:'2-digit',month:'2-digit',year:'numeric'}).format(new Date(value));
const reportGroupDate = value => new Intl.DateTimeFormat('es-AR',{day:'2-digit',month:'2-digit',year:'numeric',hour:'2-digit',minute:'2-digit'}).format(new Date(value));
const englishMonths = ['January','February','March','April','May','June','July','August','September','October','November','December'];
const ordinal = day => `${day}${day%100>=11&&day%100<=13?'th':({1:'st',2:'nd',3:'rd'}[day%10]||'th')}`;
const toEnglishDate = value => { const match=String(value||'').match(/^(\d{4})-(\d{2})-(\d{2})$/); return match?`${englishMonths[Number(match[2])-1]} ${ordinal(Number(match[3]))}, ${match[1]}`:(value||''); };
const toIsoDate = value => { const match=String(value||'').trim().match(/^([A-Za-z]+)\s+(\d{1,2})(?:st|nd|rd|th),\s*(\d{4})$/i); if(!match)return /^\d{4}-\d{2}-\d{2}$/.test(value||'')?value:''; const month=englishMonths.findIndex(item=>item.toLowerCase()===match[1].toLowerCase()); if(month<0)return ''; const day=Number(match[2]),year=Number(match[3]),date=new Date(Date.UTC(year,month,day)); return date.getUTCFullYear()===year&&date.getUTCMonth()===month&&date.getUTCDate()===day?`${year}-${String(month+1).padStart(2,'0')}-${String(day).padStart(2,'0')}`:''; };
const normalizeCaseOrigin = value => /ex\s*officio/i.test(value||'')?'Ex officio':(/complaint|denuncia/i.test(value||'')?'Complaint made by CBA International':'');
const formatUsd = value => `USD $${String(value||'').replace(/^(?:(?:USD|US\$|U\$S)\s*)?(?:\$\s*)*/i,'').trim()}`;
const captureToFile = capture => { const bytes=atob(capture.base64); const data=new Uint8Array(bytes.length); for(let index=0;index<bytes.length;index++)data[index]=bytes.charCodeAt(index); return new File([data],capture.filename,{type:capture.mime_type||'image/jpeg'}); };
const downloadFilename = (response,report,format) => { const disposition=response.headers?.['content-disposition']||''; const encoded=disposition.match(/filename\*=UTF-8''([^;]+)/i)?.[1]; const quoted=disposition.match(/filename="([^"]+)"/i)?.[1]; if(encoded){try{return decodeURIComponent(encoded);}catch{/* usa el nombre alternativo */}} return quoted||`${report.internal_reference||`INFORME-${report.id}`}_SEIZURE_REPORT.${format}`; };

export default function SeizureReports() {
  const [items,setItems]=useState([]), [brands,setBrands]=useState([]), [showForm,setShowForm]=useState(false);
  const [form,setForm]=useState(blank), [documents,setDocuments]=useState([]), [photos,setPhotos]=useState([]);
  const [listedProducts,setListedProducts]=useState([]), [productListName,setProductListName]=useState('');
  const [editingId,setEditingId]=useState(null), [storedFiles,setStoredFiles]=useState([]), [history,setHistory]=useState(null);
  const [search,setSearch]=useState(''), [status,setStatus]=useState(''), [brandFilter,setBrandFilter]=useState('');
  const [collapsedGroups,setCollapsedGroups]=useState(()=>new Set());
  const [loading,setLoading]=useState(false), [message,setMessage]=useState('');
  const documentInputRef=useRef(null), photoInputRef=useRef(null), productListInputRef=useRef(null), impactTextInputRef=useRef(null), photoBrandRef=useRef(''), requestSessionRef=useRef(0);
  const productBrands = useMemo(() => [...new Set(form.products.map(product=>product.brand_name?.trim()).filter(Boolean))], [form.products]);
  const groupedItems = useMemo(()=>{
    const groups=new Map();
    for(const report of items){
      const id=report.generation_group||`report-${report.id}`;
      const label=reportGroupDate(report.created_at);
      if(!groups.has(id))groups.set(id,{id,label,timestamp:new Date(report.created_at).getTime(),reports:[]});
      groups.get(id).reports.push(report);
    }
    return [...groups.values()].sort((a,b)=>b.timestamp-a.timestamp);
  },[items]);
  const toggleGroup=id=>setCollapsedGroups(current=>{const next=new Set(current);if(next.has(id))next.delete(id);else next.add(id);return next;});
  const load=async()=>{ const {data}=await listSeizureReports({search:search||undefined,status:status||undefined,brand_id:brandFilter||undefined}); setItems(data.items||[]); };
  useEffect(()=>{ getBrands().then(r=>setBrands(r.data||[])); },[]);
  useEffect(()=>{ const timer=setTimeout(()=>load().catch(()=>setMessage('No se pudo cargar el listado.')),200); return()=>clearTimeout(timer); },[search,status,brandFilter]);
  const set=(key,value)=>setForm(current=>({...current,[key]:value}));
  const addPhotos=async(files,brandName)=>{ const assignedBrand=brandName?.trim(); if(!assignedBrand){setMessage('Primero cargá las marcas y elegí en cuál vas a agregar las fotografías.');return;} const selected=Array.from(files||[]).filter(file=>file.type.startsWith('image/')||/\.(?:jpe?g|png|webp)$/i.test(file.name)); setPhotos(current=>[...current,...selected.map(file=>({file,caption:'',establishment:'',brand_name:assignedBrand}))]); if(!selected.length){setMessage('Seleccioná fotografías JPG, PNG o WEBP.');return;} try { const {data}=await analyzeSeizurePhotos(selected); if(data.police_agency){ setForm(current=>({...current,authorities_notes:[current.authorities_notes,`Posible fuerza observada por OCR de fotografías: ${data.police_agency}`].filter(Boolean).join('; ')})); } } catch { /* Las fotos igualmente quedan adjuntas. */ } };
  const openPhotoPicker=(brandName)=>{ photoBrandRef.current=brandName; photoInputRef.current?.click(); };
  const removePhoto=(index)=>setPhotos(current=>current.filter((_,i)=>i!==index));
  const setPhotoMeta=(index,key,value)=>setPhotos(current=>current.map((item,i)=>i===index?{...item,[key]:value}:item));
  const removeDocument=(index)=>setDocuments(current=>current.filter((_,i)=>i!==index));
  const setRow=(kind,index,key,value)=>setForm(current=>({...current,[kind]:current[kind].map((row,i)=>i===index?{...row,[key]:value}:row)}));
  const addRow=(kind)=>setForm(current=>({...current,[kind]:[...current[kind],kind==='targets'?{establishment_name:'',address:'',city:'',province:'',country:current.country,investigated_party:''}:{brand_name:current.brand_names.join(', '),client_name:current.client_name,category:'',description:'',quantity:0,unit:'unidades',establishment:''}]}));
  const removeRow=(kind,index)=>{ if(kind==='products'){ const removedBrand=form.products[index]?.brand_name?.trim(); if(removedBrand)setPhotos(current=>current.filter(photo=>photo.brand_name!==removedBrand)); } setForm(current=>({...current,[kind]:current[kind].filter((_,i)=>i!==index)})); };
  const parsePolice=async(files)=>{ const session=requestSessionRef.current; const file=Array.from(files).find(item=>item.type==='application/pdf'); if(!file){setMessage('Seleccioná un parte policial en formato PDF.');return;} setDocuments([file]); setLoading(true); try { const {data}=await extractPolicePdf(file); if(session!==requestSessionRef.current)return; setForm(current=>{ const extractedTargets=data.target_details?.length?data.target_details:(data.targets?.length?data.targets.map(address=>({establishment_name:'',address,city:data.city||current.city,province:data.province||current.province,country:current.country,investigated_party:''})):current.targets); const targetsWithInfringers=extractedTargets.map((target,index)=>index===0&&data.infringers?{...target,investigated_party:data.infringers}:target); return {...current,operation_date:data.operation_date?toEnglishDate(data.operation_date):current.operation_date,case_origin:normalizeCaseOrigin(data.case_origin)||current.case_origin,action_type:data.action_type||current.action_type,province:data.province||current.province,city:data.city||current.city,police_agency:data.intervening_agencies_explicit?(data.police_agency||''):'',police_unit:data.police_unit||current.police_unit,court:data.court||current.court,judge:data.judge||current.judge,operation_summary:data.operation_summary||current.operation_summary,targets:targetsWithInfringers}; }); const completed=[data.operation_date&&'fecha',data.target_details?.length&&'domicilio',data.police_agency&&'fuerza interviniente',data.court&&'Fiscalía/Juzgado',data.infringers&&'imputados/detenidos'].filter(Boolean); setMessage(`Parte analizado: se completaron ${completed.join(', ')||'los datos disponibles'}. Los productos se cargarán únicamente desde el listado de cantidades y precios.`); } catch { if(session===requestSessionRef.current)setMessage('No se pudo extraer información del PDF. Podés completar los datos visibles antes de generar.'); } finally { if(session===requestSessionRef.current)setLoading(false); } };
  const parseProductList=async(file)=>{ if(!file)return; const session=requestSessionRef.current; setProductListName(file.name); setLoading(true); try { const {data}=await extractSeizureProductList(file); if(session!==requestSessionRef.current)return; const rows=data.products||[]; setListedProducts(rows); if(rows.length){ const names=rows.map(row=>row.brand_name); const products=rows.map(row=>({brand_name:row.brand_name,client_name:row.brand_name,category:'Mercadería incautada',description:row.quantity>0?'Cantidad informada en el listado adjunto':'Marca informada en el listado; completar cantidad',quantity:row.quantity,unit:'unidades',establishment:'',notes:row.proposed_fees?formatUsd(row.proposed_fees):'N/A'})); const incomplete=rows.filter(row=>!row.quantity||!row.proposed_fees).length; setForm(current=>({...current,brand_names:names,brand_id:brands.find(item=>item.nombre.toLowerCase()===names[0].toLowerCase())?.id||'',proposed_fees:'Ver detalle por marca',products})); setMessage(incomplete?`Listado leído: se cargaron ${rows.length} marcas. ${incomplete} tienen cantidad o precio pendiente para completar.`:`Listado leído: se cargaron automáticamente ${rows.length} marcas, sus cantidades y precios.`); } else setMessage('No se encontraron marcas reconocibles en el listado.'); } catch(err){ if(session===requestSessionRef.current)setMessage(err.response?.data?.detail||'No se pudo leer el listado.'); } finally {if(session===requestSessionRef.current)setLoading(false);} };
  const parseExternalImpact=async(file)=>{ if(!file)return; const session=requestSessionRef.current; setLoading(true); setMessage('Leyendo enlaces y generando las capturas automáticas…'); try { const {data}=await extractSeizureExternalImpact(file); if(session!==requestSessionRef.current)return; const automatic=(data.captures||[]).map(capture=>({file:captureToFile(capture),caption:capture.url||'',establishment:capture.title||'',brand_name:capture.section==='politics'?POLITICAL_IMPACT_PHOTO_SCOPE:MEDIA_IMPACT_PHOTO_SCOPE})); setPhotos(current=>[...current.filter(photo=>![MEDIA_IMPACT_PHOTO_SCOPE,POLITICAL_IMPACT_PHOTO_SCOPE].includes(photo.brand_name)),...automatic]); setForm(current=>({...current,media_impact:data.media_impact||'N/A',political_impact:data.political_impact||'N/A'})); const failed=data.capture_errors?.length||0; setMessage(`Impacto externo cargado y ${automatic.length} ${automatic.length===1?'captura generada':'capturas generadas'} automáticamente${failed?`; ${failed} enlaces no pudieron capturarse`:''}.`); } catch(err){ if(session===requestSessionRef.current)setMessage(err.response?.data?.detail||'No se pudo leer el TXT de impacto externo.'); } finally {if(session===requestSessionRef.current)setLoading(false);} };
  const resetForm=()=>{ requestSessionRef.current+=1; setForm({...blank,targets:blank.targets.map(x=>({...x})),products:blank.products.map(x=>({...x}))}); setDocuments([]); setPhotos([]); setListedProducts([]); setProductListName(''); setStoredFiles([]); setEditingId(null); setLoading(false); };
  const validateProductSelection=()=>{ const valid=form.products.some(product=>product.brand_name?.trim()&&Number(product.quantity)>0); if(valid)return true; setMessage('Falta adjuntar el listado de cantidades y precios para completar los productos.'); document.querySelector('.seizure-product-list-card')?.scrollIntoView({behavior:'smooth',block:'center'}); return false; };
  const validatePhotoBrands=()=>{ const valid=new Set([...productBrands.map(name=>name.toLowerCase()),GENERAL_PHOTO_SCOPE.toLowerCase(),MEDIA_IMPACT_PHOTO_SCOPE.toLowerCase(),POLITICAL_IMPACT_PHOTO_SCOPE.toLowerCase()]); const pending=photos.some(photo=>!valid.has(photo.brand_name?.trim().toLowerCase())); const stored=storedFiles.some(file=>file.kind==='photo'&&!valid.has(file.brand_name?.trim().toLowerCase())); if(!pending&&!stored)return true; setMessage('Asigná una marca válida a cada fotografía antes de guardar.'); document.querySelector('.seizure-photos-card')?.scrollIntoView({behavior:'smooth',block:'center'}); return false; };
  const validateOperationDate=()=>{ if(!form.operation_date||toIsoDate(form.operation_date))return true; setMessage('El parte contiene una fecha que no pudo interpretarse automáticamente.'); document.querySelector('.procedure-date')?.scrollIntoView({behavior:'smooth',block:'center'}); return false; };
  const openNew=()=>{ resetForm(); setShowForm(true); };
  const editReport=async(id)=>{ const session=requestSessionRef.current; setLoading(true); try { const {data}=await getSeizureReport(id); if(session!==requestSessionRef.current)return; setEditingId(id); setStoredFiles(data.files||[]); setForm({...blank,...data,brand_id:data.brand_id||'',brand_names:data.brand_names?.length?data.brand_names:(data.brand_name?[data.brand_name]:[]),operation_date:toEnglishDate(data.operation_date),case_origin:normalizeCaseOrigin(data.case_origin),targets:data.targets?.length?data.targets:blank.targets,products:data.products?.length?data.products:blank.products}); setShowForm(true); window.scrollTo({top:0,behavior:'smooth'}); } catch { if(session===requestSessionRef.current)setMessage('No se pudo abrir el borrador.'); } finally { if(session===requestSessionRef.current)setLoading(false); } };
  const persistSeparatedReports=async()=>{
    const payload={...form,operation_date:toIsoDate(form.operation_date)||null,brand_id:form.brand_id?Number(form.brand_id):null,targets:form.targets.filter(target=>target.address?.trim()),products:form.products.filter(product=>product.brand_name?.trim()).map(p=>({...p,quantity:Number(p.quantity)||0}))};
    const {data}=editingId?await updateSeizureReport(editingId,payload):await createSeizureReport(payload);
    setEditingId(data.id);
    if(documents.length)await uploadSeizureDocuments(data.id,documents);
    if(photos.length){
      const uploaded=await uploadSeizurePhotos(data.id,photos.map(item=>item.file));
      for(let index=0;index<uploaded.length;index++){
        const fileId=uploaded[index].data?.[0]?.id;
        if(fileId)await updateSeizureFile(data.id,fileId,{caption:photos[index].caption||null,establishment:photos[index].establishment||null,brand_name:photos[index].brand_name||null});
      }
    }
    const separated=await splitSeizureReportProducts(data.id);
    return separated.data||[data];
  };
  const saveDraft=async()=>{
    if(!validateOperationDate()||!validatePhotoBrands())return;
    setLoading(true);setMessage('');
    try{
      const reports=await persistSeparatedReports();
      setMessage(`${reports.length} ${reports.length===1?'informe guardado':'informes separados guardados'} como borrador.`);
      resetForm();setShowForm(false);await load();window.scrollTo({top:0,behavior:'smooth'});
    }catch(err){setMessage(err.response?.data?.detail||'No se pudo guardar el informe.');}
    finally{setLoading(false);}
  };
  const submit=async(e)=>{
    e.preventDefault();if(!validateProductSelection()||!validateOperationDate()||!validatePhotoBrands())return;
    if(!editingId&&documents.length!==1){setMessage('Seleccioná el parte policial PDF antes de generar.');return;}
    setLoading(true);setMessage('');let reportId=editingId;
    try{
      const reports=await persistSeparatedReports();
      reportId=reports[0]?.id||reportId;
      for(const report of reports){
        const response=await downloadSeizureReport(report.id,'docx');
        const url=URL.createObjectURL(response.data);
        const link=document.createElement('a');
        link.href=url;link.download=`${report.internal_reference||`informe-${report.id}`}_${report.brand_name||report.client_name||'PRODUCTO'}_SEIZURE_REPORT.docx`;
        document.body.appendChild(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(url),1000);
      }
      setMessage(`${reports.length} ${reports.length===1?'informe Word generado':'informes Word separados generados'} correctamente.`);
      resetForm();setShowForm(false);await load();
    }catch(err){
      let detail=err.response?.data?.detail;
      if(err.response?.data instanceof Blob){try{detail=JSON.parse(await err.response.data.text())?.detail;}catch{/* respuesta no JSON */}}
      setMessage(reportId?`El informe #${reportId} quedó guardado, pero no se pudo generar el Word: ${detail||'revisá los archivos adjuntos'}.`:(detail||'No se pudo generar el informe.'));
      await load().catch(()=>{});
    }finally{setLoading(false);}
  };
  const download=async(report,format)=>{ const response=await downloadSeizureReport(report.id,format); const url=URL.createObjectURL(response.data); const a=document.createElement('a'); a.href=url; a.download=downloadFilename(response,report,format); document.body.appendChild(a); a.click(); a.remove(); setTimeout(()=>URL.revokeObjectURL(url),1000); };
  const previewPdf=async(id)=>{ const tab=window.open('','_blank'); try { const {data}=await downloadSeizureReport(id,'pdf'); const url=URL.createObjectURL(data); tab.location=url; setTimeout(()=>URL.revokeObjectURL(url),60000); } catch { tab.close(); setMessage('No se pudo generar la vista previa.'); } };
  const changeStatus=async(id,nextStatus)=>{ try { await transitionSeizureReport(id,nextStatus); setMessage(`Estado actualizado a ${statusLabel(nextStatus)}.`); await load(); } catch(err){ setMessage(err.response?.data?.detail||'No se pudo cambiar el estado.'); } };
  const moveFile=async(index,direction)=>{ const next=[...storedFiles], target=index+direction; if(target<0||target>=next.length)return; [next[index],next[target]]=[next[target],next[index]]; setStoredFiles(next); await reorderSeizureFiles(editingId,next.map(f=>f.id)); };
  const patchFile=async(fileId,values)=>{ const {data}=await updateSeizureFile(editingId,fileId,values); setStoredFiles(current=>current.map(file=>file.id===fileId?data:file)); };
  const removeStoredFile=async(fileId)=>{ await deleteSeizureFile(editingId,fileId); setStoredFiles(current=>current.filter(file=>file.id!==fileId)); };
  const showHistory=async(id)=>{ const {data}=await getSeizureHistory(id); setHistory({id,rows:data}); };

  return <div className="page-container seizure-page">
    <header className="seizure-hero"><div><span>ARGENTINA · SEIZURE REPORT</span><h1>Informes de Allanamiento</h1><p>Gestión confidencial de operativos, evidencia y documentación corporativa.</p></div><button className="btn-primary" onClick={()=>{if(showForm){resetForm();setShowForm(false);}else openNew();}}>{showForm?<FaTimes/>:<FaPlus/>}{showForm?'Cerrar':'Crear informe'}</button></header>
    {message&&<div className="seizure-message">{message}</div>}
    {showForm ? <form onSubmit={submit} className="seizure-form">
      <section className="seizure-card"><h2><FaFileAlt/> Parte policial</h2><p>Subí un PDF. El sistema extrae los datos disponibles y completa la plantilla.</p><input ref={documentInputRef} className="seizure-native-file" type="file" accept="application/pdf" onChange={e=>{if(e.target.files.length)parsePolice(e.target.files);e.target.value='';}}/><div className="seizure-drop" role="button" tabIndex="0" onClick={()=>documentInputRef.current?.click()} onKeyDown={e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();documentInputRef.current?.click();}}} onDragOver={e=>e.preventDefault()} onDrop={e=>{e.preventDefault();parsePolice(e.dataTransfer.files);}}><strong>Soltá el parte policial PDF o hacé clic</strong><small>{documents.length?documents[0].name:'Un solo archivo PDF · máximo 20 MB'}</small></div>{documents.length>0&&<div className="selected-file-list">{documents.map((file,index)=><div key={`${file.name}-${file.lastModified}`}><span>{file.name} · {(file.size/1048576).toFixed(1)} MB</span><button type="button" onClick={()=>removeDocument(index)}><FaTimes/></button></div>)}</div>}</section>
      <section className="seizure-card seizure-product-list-card"><h2><FaFileAlt/> Listado de cantidades y precios</h2><p>Adjuntá el listado recibido junto al parte. Todas las marcas se cargan automáticamente.</p><input ref={productListInputRef} className="seizure-native-file" type="file" accept="image/jpeg,image/png,image/webp,application/pdf,.docx,.txt" onChange={e=>{parseProductList(e.target.files?.[0]);e.target.value='';}}/><div className="seizure-drop" role="button" tabIndex="0" onClick={()=>productListInputRef.current?.click()} onKeyDown={e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();productListInputRef.current?.click();}}} onDragOver={e=>e.preventDefault()} onDrop={e=>{e.preventDefault();parseProductList(e.dataTransfer.files?.[0]);}}><strong>Soltá el listado o hacé clic</strong><small>{productListName||'Imagen, PDF, Word o TXT · máximo 20 MB'}</small></div>{listedProducts.length>0&&<div className="seizure-list-summary">{listedProducts.map(row=><div key={row.brand_name}><strong>{row.brand_name}</strong><span>{row.quantity.toLocaleString()} unidades</span><b>{row.proposed_fees?formatUsd(row.proposed_fees):'N/A'}</b></div>)}</div>}</section>
      <section className="seizure-card external-impact-card">
        <h2><FaFileAlt/> Media y política</h2>
        <p>Subí únicamente un TXT con los bloques <strong>Media:</strong> y <strong>Government:</strong>. El sistema abre los enlaces de Media y captura automáticamente el título de cada nota.</p>
        <input ref={impactTextInputRef} className="seizure-native-file" type="file" accept=".txt,text/plain" onChange={e=>{parseExternalImpact(e.target.files?.[0]);e.target.value='';}}/>
        <button className="external-impact-upload" type="button" onClick={()=>impactTextInputRef.current?.click()}><FaPlus/> Agregar TXT de impacto externo</button>
        <div className="seizure-grid external-impact-fields"><label>Media detectado<textarea rows="3" value={form.media_impact} readOnly/></label><label>Politics / Government detectado<textarea rows="3" value={form.political_impact} readOnly/></label></div>
        <div className="media-impact-evidence">
          <div><strong>Capturas automáticas de Media y Politics</strong><small>Se generan desde los enlaces del TXT y se muestran en su apartado correspondiente.</small></div>
          <div className="brand-evidence-grid">
            {photos.map((item,index)=>({item,index})).filter(({item})=>[MEDIA_IMPACT_PHOTO_SCOPE,POLITICAL_IMPACT_PHOTO_SCOPE].includes(item.brand_name)).map(({item,index})=><div className="brand-evidence-item" key={`impact-${item.file.name}-${item.file.lastModified}-${index}`}><img src={URL.createObjectURL(item.file)} alt={item.caption||item.file.name}/><strong>{item.brand_name===POLITICAL_IMPACT_PHOTO_SCOPE?'POLITICS':'MEDIA'}</strong><small>{item.caption||item.file.name}</small></div>)}
            {storedFiles.filter(file=>file.kind==='photo'&&[MEDIA_IMPACT_PHOTO_SCOPE,POLITICAL_IMPACT_PHOTO_SCOPE].includes(file.brand_name)).map(file=><div className="brand-evidence-item stored" key={file.id}><strong>{file.brand_name===POLITICAL_IMPACT_PHOTO_SCOPE?'POLITICS':'MEDIA'}</strong><small>{file.caption||file.original_name}</small></div>)}
            {!photos.some(item=>[MEDIA_IMPACT_PHOTO_SCOPE,POLITICAL_IMPACT_PHOTO_SCOPE].includes(item.brand_name))&&!storedFiles.some(file=>file.kind==='photo'&&[MEDIA_IMPACT_PHOTO_SCOPE,POLITICAL_IMPACT_PHOTO_SCOPE].includes(file.brand_name))&&<div className="automatic-capture-empty">Las capturas aparecerán aquí después de cargar el TXT.</div>}
          </div>
        </div>
      </section>
      <section className="seizure-card seizure-photos-card">
        <h2><FaCamera/> Fotos y evidencia por marca</h2>
        <p>Primero cargá las marcas. Después agregá las fotografías desde el bloque de la marca correspondiente.</p>
        <input ref={photoInputRef} className="seizure-native-file" multiple type="file" accept="image/jpeg,image/png,image/webp" onChange={e=>{if(e.target.files.length)addPhotos(e.target.files,photoBrandRef.current);e.target.value='';}}/>
        {productBrands.length>0&&<div className="general-photo-group" onDragOver={e=>e.preventDefault()} onDrop={e=>{e.preventDefault();addPhotos(e.dataTransfer.files,GENERAL_PHOTO_SCOPE);}}>
          <div><h3>Fotos generales</h3><p>Estas fotografías se repetirán en todos los informes generados.</p></div>
          <div className="brand-evidence-grid">
            {photos.map((item,index)=>({item,index})).filter(({item})=>item.brand_name===GENERAL_PHOTO_SCOPE).map(({item,index})=><div className="brand-evidence-item" key={`general-${item.file.name}-${item.file.lastModified}-${index}`}><img src={URL.createObjectURL(item.file)} alt={item.file.name}/><small>{item.file.name}</small><input value={item.caption} onChange={e=>setPhotoMeta(index,'caption',e.target.value)} placeholder="Descripción general"/><input value={item.establishment} onChange={e=>setPhotoMeta(index,'establishment',e.target.value)} placeholder="Establecimiento"/><button type="button" onClick={()=>removePhoto(index)}><FaTimes/> Quitar</button></div>)}
            {storedFiles.filter(file=>file.kind==='photo'&&file.brand_name===GENERAL_PHOTO_SCOPE).map(file=><div className="brand-evidence-item stored" key={file.id}><strong>{file.original_name}</strong><input defaultValue={file.caption||''} placeholder="Descripción general" onBlur={e=>patchFile(file.id,{caption:e.target.value})}/><input defaultValue={file.establishment||''} placeholder="Establecimiento" onBlur={e=>patchFile(file.id,{establishment:e.target.value})}/><label><input type="checkbox" checked={file.include_in_report} onChange={e=>patchFile(file.id,{include_in_report:e.target.checked})}/> Incluir</label><button type="button" onClick={()=>removeStoredFile(file.id)}><FaTimes/> Quitar</button></div>)}
            <button className="brand-photo-add" type="button" onClick={()=>openPhotoPicker(GENERAL_PHOTO_SCOPE)}><FaCamera/><strong>Agregar fotos generales</strong><small>Arrastrá o seleccioná</small></button>
          </div>
        </div>}
        {productBrands.length===0?<div className="photo-brands-disabled"><strong>Fotos deshabilitadas</strong><span>Cargá primero el listado de cantidades y precios o agregá los productos para habilitar esta sección.</span></div>:<div className="photo-brand-groups">
          {productBrands.map(name=>{
            const product=form.products.find(row=>row.brand_name?.trim()===name)||{};
            const pendingForBrand=photos.map((item,index)=>({item,index})).filter(({item})=>item.brand_name===name);
            const storedForBrand=storedFiles.map((file,index)=>({file,index})).filter(({file})=>file.kind==='photo'&&file.brand_name===name);
            const evidenceCount=pendingForBrand.length+storedForBrand.length;
            const informedValue=product.notes?.trim();
            const hasPrice=informedValue&&informedValue.toUpperCase()!=='N/A';
            return <div className="photo-brand-group" key={name} onDragOver={e=>e.preventDefault()} onDrop={e=>{e.preventDefault();addPhotos(e.dataTransfer.files,name);}}>
              <div className="photo-brand-header"><div><strong>{name}</strong><small className={evidenceCount?'has-evidence':'without-evidence'}>{evidenceCount?'Con evidencia':'Sin evidencia'}</small></div></div>
              <div className="photo-brand-summary"><div><span>Cantidad</span><strong>{Number(product.quantity||0).toLocaleString('es-AR')}</strong><small>{product.unit||'unidades'}</small></div><div><span>Valor informado</span><strong className={hasPrice?'has-price':'without-price'}>{hasPrice?informedValue:'Sin precio'}</strong></div></div>
              <div className="photo-evidence-label"><span>Evidencias fotográficas</span><b>{evidenceCount} {evidenceCount===1?'foto':'fotos'}</b></div>
              <div className="brand-evidence-grid">
                {pendingForBrand.map(({item,index})=><div className="brand-evidence-item" key={`${item.file.name}-${item.file.lastModified}-${index}`}><img src={URL.createObjectURL(item.file)} alt={item.file.name}/><small>{item.file.name}</small><input value={item.caption} onChange={e=>setPhotoMeta(index,'caption',e.target.value)} placeholder="Descripción"/><input value={item.establishment} onChange={e=>setPhotoMeta(index,'establishment',e.target.value)} placeholder="Establecimiento"/><button type="button" onClick={()=>removePhoto(index)}><FaTimes/> Quitar</button></div>)}
                {storedForBrand.map(({file,index})=><div className="brand-evidence-item stored" key={file.id}><strong>{file.original_name}</strong><input defaultValue={file.caption||''} placeholder="Descripción" onBlur={e=>patchFile(file.id,{caption:e.target.value})}/><input defaultValue={file.establishment||''} placeholder="Establecimiento" onBlur={e=>patchFile(file.id,{establishment:e.target.value})}/><label><input type="checkbox" checked={file.include_in_report} onChange={e=>patchFile(file.id,{include_in_report:e.target.checked})}/> Incluir</label><div className="stored-photo-actions"><button type="button" onClick={()=>moveFile(index,-1)}>↑</button><button type="button" onClick={()=>moveFile(index,1)}>↓</button><button type="button" onClick={()=>removeStoredFile(file.id)}><FaTimes/></button></div></div>)}
                <button className="brand-photo-add" type="button" onClick={()=>openPhotoPicker(name)}><FaCamera/><strong>{evidenceCount?'Agregar más':'Agregar fotos'}</strong><small>Arrastrá o seleccioná</small></button>
              </div>
            </div>;
          })}
        </div>}
        {storedFiles.some(file=>file.kind==='photo'&&!file.brand_name)&&<div className="unassigned-stored-photos"><strong>Fotografías anteriores sin marca</strong><p>Asignales una marca o marcá que son generales para poder guardar.</p>{storedFiles.filter(file=>file.kind==='photo'&&!file.brand_name).map(file=><label key={file.id}>{file.original_name}<select value="" onChange={e=>patchFile(file.id,{brand_name:e.target.value||null})}><option value="">Seleccionar alcance</option><option value={GENERAL_PHOTO_SCOPE}>Foto general</option>{productBrands.map(name=><option key={name} value={name}>{name}</option>)}</select></label>)}</div>}
      </section>
      <section className="seizure-card"><h2>Fuerzas intervinientes</h2><p>Se completa desde el parte y también mediante OCR de las fotografías. Podés corregir el resultado.</p><div className="seizure-grid"><label>Fuerza interviniente<select value={form.police_agency} onChange={e=>set('police_agency',e.target.value)}><option value="">Seleccionar fuerza</option>{form.police_agency&&!policeAgencyOptions.includes(form.police_agency)&&<option value={form.police_agency}>{form.police_agency}</option>}{policeAgencyOptions.map(name=><option key={name} value={name}>{name}</option>)}</select></label><label>Unidad / División<input value={form.police_unit} onChange={e=>set('police_unit',e.target.value)}/></label></div></section>
      <section className="seizure-card"><h2>Datos del procedimiento</h2><p>La fecha, la Fiscalía o el Juzgado se detectan automáticamente desde el parte.</p><div className="seizure-grid"><label className="procedure-date">Fecha detectada<input placeholder="Se completa desde el parte policial" value={form.operation_date} readOnly/></label><label>Origin of the case<select value={caseOriginOptions.includes(form.case_origin)?form.case_origin:''} onChange={e=>set('case_origin',e.target.value)}><option value="">Seleccionar origen</option>{caseOriginOptions.map(option=><option key={option} value={option}>{option}</option>)}</select></label><label className="full-field">Fiscalía o Juzgado<input value={form.court} onChange={e=>set('court',e.target.value)} placeholder="Ej. Fiscalía Nacional Nº 10 / Juzgado interviniente"/></label></div><div className="procedure-targets"><strong>Ubicaciones detectadas</strong>{form.targets.filter(target=>target.address?.trim()).length===0?<small>No se detectó una ubicación en el parte policial.</small>:form.targets.filter(target=>target.address?.trim()).map((target,index)=><div className="procedure-target-row" key={`${target.address}-${index}`}><input value={target.address} readOnly/></div>)}</div></section>
      <div className="seizure-form-actions"><button type="button" className="seizure-submit secondary" disabled={loading} onClick={saveDraft}><FaSave/>{loading?'Guardando…':'Guardar'}</button><button type="submit" className="seizure-submit" disabled={loading}><FaDownload/>{loading?'Procesando…':'Generar informe Word'}</button></div>
    </form> : <>
      <div className="seizure-toolbar"><div><FaSearch/><input placeholder="Buscar referencia" value={search} onChange={e=>setSearch(e.target.value)}/></div><select value={brandFilter} onChange={e=>setBrandFilter(e.target.value)}><option value="">Todas las marcas</option>{brands.map(b=><option key={b.id} value={b.id}>{b.nombre}</option>)}</select><select value={status} onChange={e=>setStatus(e.target.value)}><option value="">Todos los estados</option>{states.map(s=><option key={s} value={s}>{statusLabel(s)}</option>)}</select></div>
      <div className="seizure-list">{items.length===0?<div className="seizure-empty">No hay informes con esos filtros.</div>:groupedItems.map(group=>{const collapsed=collapsedGroups.has(group.id);return <section className="seizure-date-group" key={group.id}><button type="button" className="seizure-date-heading" onClick={()=>toggleGroup(group.id)} aria-expanded={!collapsed}><span>{collapsed?'▸':'▾'} Informes generados</span><strong>{group.label}</strong><small>{group.reports.length} {group.reports.length===1?'informe':'informes'}</small></button>{!collapsed&&<div className="seizure-date-reports">{group.reports.map(r=><article key={r.id} className="seizure-list-card"><div><small>{`${r.status==='APROBACION'&&r.internal_reference?r.internal_reference:`${statusLabel(r.status).toUpperCase()} #${r.id}`} - ${reportDate(r.created_at)}`}</small><h3>{r.brand_names?.join(', ')||r.brand_name||r.client_name||'Sin marca'}</h3><p>{[r.city,r.province,r.country].filter(Boolean).join(', ')} · {r.seized_goods_total.toLocaleString()} productos</p></div><span className={`seizure-status status-${r.status.toLowerCase()}`}>{statusLabel(r.status)}</span><div className="seizure-actions">{r.status==='BORRADOR'&&<button onClick={()=>editReport(r.id)}><FaEdit/> Editar</button>}{r.status==='BORRADOR'&&<button className="status-change-button" onClick={()=>changeStatus(r.id,'REVISION')}>Cambiar a Revisión</button>}{r.status==='REVISION'&&<button className="status-change-button approval-button" onClick={()=>changeStatus(r.id,'APROBACION')}>Cambiar a Aprobación</button>}<button onClick={()=>showHistory(r.id)}><FaHistory/> Historial</button><button onClick={()=>previewPdf(r.id)}>Vista previa</button><button onClick={()=>download(r,'docx')}><FaDownload/> Word</button><button onClick={()=>download(r,'pdf')}><FaDownload/> PDF</button></div></article>)}</div>}</section>;})}</div>
    </>}
    {history&&<div className="seizure-modal" onClick={()=>setHistory(null)}><div onClick={e=>e.stopPropagation()}><button className="modal-close" onClick={()=>setHistory(null)}><FaTimes/></button><h2>Historial del informe #{history.id}</h2>{history.rows.map((row,index)=><p key={index}><strong>{statusLabel(row.to_status)}</strong><br/><small>{new Date(row.created_at).toLocaleString()} · {row.comment||'Sin observación'}</small></p>)}</div></div>}
  </div>;
}
