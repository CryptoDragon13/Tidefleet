const $=s=>document.querySelector(s),dlg=$('dialog'),page=$('#page'),tm=()=>Date.now(),tg=window.Telegram?.WebApp,live=!!tg?.initData
tg?.ready()
let en=localStorage.lang=='en',t=(a,b)=>en?b:a,tab=0,timeout
const key='tide3-'+(tg?.initDataUnsafe?.user?.id||'guest'),s=JSON.parse(localStorage.getItem(key)||'null')||{bal:4.04,n:2,pool:2.45,at:tm(),logs:[],day:'',ref:0,friends:[],id:Math.random().toString(36).slice(2,10)},save=()=>localStorage.setItem(key,JSON.stringify(s))
const names=['النسيم','اليمامة','الصقر','الزمرد','الشفق','الشمس','اللؤلؤة','اللهيب','الغراب','العاصفة','العنقاء','التاج'],english=['Breeze','Dove','Falcon','Emerald','Twilight','Sunrise','Pearl','Inferno','Raven','Storm','Phoenix','Crown'],price=[1,3,5,10,25,50,75,100,250,500,750,1000],daily=[.1,.36,.7,1.6,4.5,10,16.5,24,65,140,225,320],nameOf=i=>(en?english:names)[i],rate=()=>daily.slice(0,s.n).reduce((a,b)=>a+b,0),pool=()=>s.pool+Math.max(0,tm()-s.at)*rate()/86400000,day=()=>new Date().toISOString().slice(0,10),fmt=x=>'<b dir="ltr">'+x.toFixed(2)+'</b>',coin='<i></i>',ship=i=>'<div class="ship" style="background-position:'+i%3*50+'% '+[-1.4,28.6,59.3,90.5][Math.floor(i/3)]+'%"></div>'
const paths=['M12 2v19M8 6h8M3 13c0 10 18 10 18 0M1 15l2-3 3 3m12 0 3-3 2 3M10 4a2 2 0 1 0 4 0 2 2 0 1 0-4 0','M3 14h18l-4 5H7zM12 2v12M9 5l-5 6h5zM15 6l5 5h-5zM3 22q3-2 6 0 3-2 6 0 3-2 6 0','M12 2v13m-5-5 5 5 5-5M4 15v6h16v-6','M12 16V3m-5 5 5-5 5 5M4 15v6h16v-6','M2 21v-2a6 6 0 0 1 12 0v2M4 7a4 4 0 1 0 8 0 4 4 0 1 0-8 0M16 4q7 3 0 7m1 3q5 1 5 7','M3 8h18v4H3zM5 12v9h14v-9M12 8v13M12 8Q3 7 6 3Q9 0 12 8Q15 0 18 3Q21 7 12 8','M5 10h14v11H5zM8 10V7a4 4 0 0 1 8 0v3']
const icon=i=>'<svg viewBox="0 0 24 24"><path d="'+paths[i]+'"/></svg>',btn=(label,action,cls='',off=false)=>'<button class="'+cls+'" onclick="'+action+'" '+(off?'disabled':'')+'>'+label+'</button>'
function toast(a){clearTimeout(timeout);$('#toast').textContent=a;$('#toast').hidden=false;timeout=setTimeout(()=>$('#toast').hidden=true,2700)}
function show(title,body){dlg.innerHTML='<div class=row><h2>'+title+'</h2>'+btn('×','dlg.close()','close')+'</div>'+body;dlg.showModal()}
function done(msg){dlg.close();s.bal=+s.bal.toFixed(6);save();render();toast(msg)}
let reviewQueue=[],reviewBusy=false
function operationStatus(status){
 return ({pending:t('بانتظار الإدارة','Pending review'),approved:t('مقبول داخل اللعبة','Approved in game'),rejected:t('مرفوض • عاد الرصيد','Rejected • Refunded'),recorded:t('مسجّلة','Recorded')})[status]||t('مسجّلة','Recorded')
}
function reviewPanel(data){
 reviewQueue=data.pending
 return '<section><h3>'+t('محفظة الاستلام','Receiving wallet')+'</h3><p>'+t('عنوان Tonkeeper العام فقط. لا تدخل كلمات الاسترداد أو المفتاح الخاص.','Public Tonkeeper address only. Never enter a recovery phrase or private key.')+'</p><form onsubmit="event.preventDefault();confirmReview(-1)"><input id=publicWallet required dir=ltr autocomplete=off spellcheck=false placeholder="UQ… / EQ…" aria-label="TON" pattern="[A-Za-z0-9_\\-]{48}" maxlength=48><button class=gift>'+t('حفظ العنوان','Save address')+'</button></form></section>'+
 '<section class=logs><div class=row><h3>'+t('طلبات السحب','Withdrawals')+'</h3>'+btn(t('تحديث','Refresh'),'adminPage()','gift')+'</div><p>'+t('الموافقة تخص عملات اللعبة فقط ولا ترسل أموالًا. الرفض يعيد المبلغ المحجوز.','Approval applies to game coins only. No money is sent. Rejection returns the reserved coins.')+'</p>'+
 (reviewQueue.map((x,i)=>'<div class=row><span dir=ltr>#'+x.id+' · ID '+x.player+'</span><small>'+new Date(x.at).toLocaleString()+'</small><span>'+fmt(x.amount)+' · '+methods[x.method]+'</span><div class=group>'+btn(t('موافقة','Approve'),'confirmReview('+i+',true)','gift')+btn(t('رفض','Reject'),'confirmReview('+i+',false)')+'</div></div>').join('')||'<small>'+t('لا توجد طلبات معلّقة','No pending requests')+'</small>')+'</section>'
}
let reviewPayload
function confirmReview(i,approve){
 const x=reviewQueue[i]
 let msg,title
 if(i===-1){
  const address=$('#publicWallet').value.trim()
  if(!/^[a-zA-Z0-9_-]{48}$/.test(address))return toast(t('تحقق من عنوان TON','Check TON address'))
  title=t('تأكيد حفظ العنوان','Confirm address')
  msg='<span dir=ltr style="overflow-wrap:anywhere">'+address+'</span>'
  reviewPayload={decision:'wallet',address}
 }else{
  title=approve?t('تأكيد الموافقة','Approve request'):t('تأكيد الرفض','Reject request')
  msg='<span dir=ltr>ID '+x.player+' · '+fmt(x.amount)+' '+methods[x.method]+'</span><br>'+(approve?t('لن يتم إرسال أموال أو خصم المبلغ مرة أخرى.','No transfer or second deduction will occur.'):t('سيعود المبلغ إلى رصيد اللاعب.','Coins will return to the player.'))
  reviewPayload={decision:approve?'approved':'rejected',id:x.id}
 }
 show(title,'<p>'+msg+'</p>'+btn(t('تأكيد','Confirm'),'submitReview()','cta'))
}
async function submitReview(){
 if(reviewBusy)return
 reviewBusy=true
 try{
  const response=await fetch('/admin/review',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({auth:tg.initData,...reviewPayload})})
  dlg.close()
  if(response.status===400)return toast(t('عنوان TON غير صالح. راجع العنوان.','Invalid TON address. Check it again.'))
  if(response.status===409)toast(t('سبق التعامل مع الطلب','Already reviewed'))
  else if(!response.ok)throw Error()
  else toast(t('تم الحفظ','Saved'))
  await sync()
 }catch{dlg.close();toast(t('تعذر التأكيد. حدّث القائمة.','Unable to confirm. Refresh the list.'))}
 finally{reviewBusy=false}
}

function paymentLookupPanel(){
 return '<section><h3>NOWPayments · '+t('استعلام عن دفعة','Payment lookup')+'</h3><p>'+t('للعرض فقط. الاستعلام لا يغيّر رصيد اللعبة.','Read only. This never changes game balances.')+'</p><form onsubmit="event.preventDefault();lookupPayment(this)"><input required dir=ltr inputmode=numeric name=pid maxlength=40 pattern="[1-9][0-9]{0,39}" placeholder="Payment ID" aria-label="Payment ID"><button class=gift>'+t('استعلام','Check status')+'</button></form><p role=status style="white-space:pre-line;overflow-wrap:anywhere"></p></section>'
}
async function lookupPayment(form){
 if(!live||!s.admin)return
 const output=form.nextElementSibling,field=form.elements.pid,button=form.querySelector('button')
 button.disabled=field.disabled=true
 output.textContent=t('جاري الاستعلام…','Checking…')
 try{
  const response=await fetch('/admin/payment-status',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({auth:tg.initData,payment_id:field.value})})
  const d=await response.json()
  if(!response.ok){
   output.textContent=({missing:t('أضف NOWPAYMENTS_API_KEY في Supabase Vault','Add NOWPAYMENTS_API_KEY in Supabase Vault'),key:t('راجع مفتاح الربط وصلاحياته','Check API key and permissions'),403:t('أعد فتح التطبيق بحساب الأدمن','Reopen as administrator'),404:t('الدفعة غير موجودة لهذا المفتاح','Payment not found for this key'),429:t('طلبات كثيرة، حاول لاحقًا','Too many requests. Retry later')})[d.error||response.status]||t('تعذّر التحقق من الدفعة','Could not verify payment')
   return
  }
  const ar={waiting:'بانتظار الدفع',confirming:'جارٍ التأكيد',confirmed:'تم التأكيد',sending:'جارٍ الإرسال',partially_paid:'دفع جزئي',finished:'مكتملة',failed:'فشلت',refunded:'مستردة',expired:'انتهت المهلة'}
  output.textContent=['#'+d.payment_id+' · '+(en?d.status:ar[d.status]),t('المطلوب ','Requested ')+d.pay_amount+' '+d.currency,t('المدفوع ','Paid ')+(d.actually_paid===null?'—':d.actually_paid+' '+d.currency)].join('\n')
 }catch{output.textContent=t('تعذّر الاتصال، حاول مجددًا','Connection failed. Retry.')}
 finally{button.disabled=field.disabled=false}
}
let adminRequest=0
async function adminPage(player=null){
 if(!live||!s.admin||tab!==4)return
 const ticket=++adminRequest
 page.innerHTML='<section><div class=row><h2>'+t('لوحة الإدارة','Administration')+'</h2>'+btn(t('الكل','Overview'),'adminPage()','gift')+'</div><form class=row onsubmit="event.preventDefault();adminPage(Number(this.elements.pid.value))"><input name=pid required type=text inputmode=numeric pattern="[0-9]{1,16}" placeholder="'+t('رقم اللاعب على تيليجرام','Telegram user ID')+'"><button>'+t('بحث','Search')+'</button></form><small>'+t('الأرصدة بعملات اللعبة','Balances in game coins')+'</small></section><div id=report></div>'
 const report=$('#report')
 if(player) $('input[name=pid]').value=player
 report.textContent=t('جارٍ التحميل…','Loading…')
 try{
 const r=await fetch('/admin',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({auth:tg.initData,player})})
 if(ticket!==adminRequest||tab!==4)return
 if(r.status===404){report.textContent=t('اللاعب غير مسجّل','Player not found');return}
 if(r.status===403){s.admin=false;tab=0;render();toast(t('أعد فتح اللعبة من تيليجرام','Reopen from Telegram'));return}
 if(!r.ok)throw Error()
 const data=await r.json(),p=data.profile
 const info=p?[[t('رقم اللاعب','Player ID'),p.id],[t('تاريخ الانضمام','Joined'),p.joined],[t('الرصيد','Balance'),fmt(p.balance)],[t('السفن','Ships'),p.ships],[t('الدعوات','Invites'),p.refs],[t('مكافآت غير مجمعة','Unclaimed rewards'),fmt(p.rewards)]]:
 [[t('اللاعبون','Players'),data.players],[t('عن طريق دعوة','Referred players'),data.invited],[t('إجمالي الإيداع','Total deposits'),fmt(data.deposits)],[t('إجمالي السحب','Total withdrawals'),fmt(data.withdrawals)]]
 report.innerHTML=(p?'':paymentLookupPanel()+reviewPanel(data))+'<section class=logs>'+info.map(([k,v])=>'<div class=row>'+k+'<span dir=ltr>'+v+'</span></div>').join('')+'</section><section class=logs><h3>'+t('أحدث العمليات','Recent activity')+'</h3>'+(data.logs.map(x=>'<div class=row><small dir=ltr>'+new Date(x.at).toLocaleDateString('en-GB')+' · #'+x.player+'</small><span>'+(x.kind===1?t('إيداع','Deposit'):t('سحب','Withdrawal'))+' '+methods[x.method]+' · '+operationStatus(x.status)+'</span>'+fmt(x.amount)+'</div>').join('')||'<p>'+t('لا توجد عمليات بعد','No activity yet')+'</p>')+'</section>'
 if(!p)$('#publicWallet').value=data.wallet||''
 }catch{report.textContent=t('تعذر تحميل البيانات. أعد المحاولة.','Unable to load data. Try again.')}
}

function render(){
document.documentElement.dir=en?'ltr':'rtl';document.documentElement.lang=en?'en':'ar'
$('header').innerHTML='<div class="group gold">'+icon(0)+'<h1>'+t('أسطول المدّ','Tidefleet')+'</h1></div><div class=group><span class=wallet>'+coin+' '+fmt(s.bal)+'</span>'+btn(en?'عربي':'EN','lang()')+'</div>'
$('nav').innerHTML=t(['الميناء','إيداع','سحب','دعوات'],['Harbor','Deposit','Withdraw','Invite']).map((v,i)=>btn(icon(i+1)+v,'tab='+i+';render()',tab==i?'on':'')).join('')
$('footer').textContent=t('الرصيد بعملات اللعبة','Balance in game coins')
if(live&&s.admin)$('nav').innerHTML+=btn(icon(6)+t('الإدارة','Admin'),'tab=4;render()',tab===4?'on':'')
if(tab===4)return adminPage()
if(tab==3)return invites()
if(tab)return wallet()
page.innerHTML='<section class=hero style="direction:rtl"><div dir="'+(en?'ltr':'rtl')+'"><p>'+t('غنائم الأسطول','Fleet treasure')+'</p><strong id=count dir=ltr></strong><small>+ '+rate().toFixed(2)+' '+t('عملة يوميًا','coins per day')+'</small>'+btn(coin+t('اجمع الغنائم','Collect loot'),'collect()','cta')+'</div></section><div class="row heading"><h2>'+t('أسطولي','My fleet')+' <small dir=ltr>'+s.n+' / 12</small></h2>'+btn(icon(5)+(s.day==day()?t('تم الاستلام','Claimed'):t('كنز اليوم','Daily chest')),'gift()','gift',s.day==day())+'</div><div class=grid>'+price.map((p,i)=>'<article class="'+(i<s.n?'owned':i==s.n?'next':'')+'"><div class=row><span dir=ltr># '+String(i+1).padStart(2,'0')+'</span><span class="'+(i<s.n?'mint':'gold')+'">'+(i<s.n?t('في البحر','At sea'):i==s.n?t('متاحة','Available'):icon(6))+'</span></div>'+ship(i)+'<h3>'+nameOf(i)+'</h3><p>'+fmt(daily[i])+' '+t('عملة يوميًا','coins/day')+'</p>'+btn(i<s.n?t('تفاصيل','Details'):coin+' '+p+' '+t('شراء','Buy'),'details('+i+')',i==s.n?'cta':'')+'</article>').join('')+'</div>';tick()}
function tick(){if($('#count'))$('#count').textContent=pool().toFixed(6)}
function lang(){en=!en;localStorage.lang=en?'en':'ar';render()}
function collect(){if(live)return sync('loot');const n=Math.floor(pool()*1e6)/1e6;s.bal+=n;s.pool=pool()-n;s.at=tm();done(t('جمعت ','Collected ')+n.toFixed(6))}
function gift(){if(s.day!=day())show(t('كنز اليوم','Daily chest'),'<p>'+t('هدية اليوم ٣ عملات. يتجدد الصندوق عند منتصف الليل بالتوقيت العالمي.','3 free coins. Resets at midnight UTC.')+'</p>'+btn(t('استلم الهدية','Claim reward'),'claim()','cta'))}
function claim(){if(live)return sync('gift');if(s.day==day())return;s.day=day();s.bal+=3;done(t('استلمت ٣ عملات','3 coins added'))}
function details(i){show(nameOf(i),ship(i)+'<p>'+t('السعر ','Price ')+fmt(price[i])+'</p><p>'+t('الإنتاج اليومي ','Daily output ')+fmt(daily[i])+' ('+Math.round(daily[i]/price[i]*100)+'%)</p><p>'+t('إنتاج ٣٠ يومًا ','30-day output ')+fmt(30*daily[i])+'</p>'+(i<s.n?t('ضمن أسطولك','Already owned'):i>s.n?t('اشترِ أولًا سفينة ','First buy ')+nameOf(i-1):s.bal<price[i]?btn(t('إيداع عملات اللعبة','Deposit game coins'),'dlg.close();tab=1;render()','cta'):btn(t('تأكيد الشراء','Confirm purchase'),'buy('+i+')','cta')))}
function buy(i){if(live)return sync('buy',i);if(i!=s.n||s.bal<price[i])return;s.pool=pool();s.at=tm();s.n++;s.bal-=price[i];done(t('انضمّت السفينة لأسطولك','Ship joined your fleet'))}
const methods=['GRAM','USDT'],min=()=>tab==1?1:3
const npLabels={ton:'TON',gram:'GRAM · TON',usdtton:'USDT · TON',btc:'BTC',eth:'ETH',ltc:'LTC'}
let npTimer, npCodes=[], npBusy=false
function npStart(){
 if(!live||!s.admin||tab!==1)return
 page.insertAdjacentHTML('afterbegin','<section><div class=row><h3 dir=ltr>NOWPayments · Sandbox</h3>'+btn(t('تحديث','Refresh'),"npLoad('list')",'gift')+'</div><p>'+t('للإدارة فقط. لا ترسل أموالًا. رصيد الاختبار منفصل عن اللعبة والسحب.','Admin only. Do not send funds. Test credits are separate from game coins and withdrawals.')+'</p><div id=npBox></div><small class=gold id=npMsg></small></section>')
 npLoad('list')
}
async function npLoad(action,code,amount,attempt=0){
 const box=$('#npBox'),msg=$('#npMsg')
 if(!box||!s.admin||tab!==1)return
 if(npBusy){if(action==='list')setTimeout(()=>npLoad('list'),500);return}
 clearTimeout(npTimer)
 npBusy=true
 msg.textContent=t('جارٍ الاتصال…','Connecting…')
 try{
 const r=await fetch('/sandbox',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({auth:tg.initData,action,code,amount})})
 const data=await r.json()
 if(box!==$('#npBox'))return
 if(!r.ok){
 const messages={
 missing:t('احفظ مفتاح الاختبار باسم NOWPAYMENTS_SANDBOX_API_KEY في Vault ثم اضغط تحديث.','Save NOWPAYMENTS_SANDBOX_API_KEY in Vault, then refresh.'),
 key:t('تحقق من مفتاح Sandbox في Vault.','Check your Sandbox API key.'),
 slow:t('انتظر ٢٠ ثانية بين الطلبات.','Wait 20 seconds between requests.'),
 mismatch:t('بيانات الدفع غير متطابقة. لم يُضف رصيد.','Payment mismatch. No credit applied.'),
 provider:t('تعذر إتمام الطلب. تحقق من الحد الأدنى وتوفر العملة ثم حدّث الصفحة.','Request failed. Check minimum and currency availability, then refresh.')}
 msg.textContent=messages[data.error]||t('تعذر الاتصال. أعد فتح اللعبة.','Connection failed. Reopen the app.')
 return
 }
 msg.textContent=''
 if(data.codes)npCodes=data.codes
 const states={waiting:t('انتظار','Waiting'),creating:t('إنشاء','Creating'),confirming:t('قيد التأكيد','Confirming'),confirmed:t('مؤكد','Confirmed'),sending:t('قيد المعالجة','Processing'),partially_paid:t('جزئي','Partial'),finished:t('مكتمل','Finished'),failed:t('فشل','Failed'),expired:t('منتهي','Expired'),refunded:t('مسترد','Refunded')}
 const active=data.orders.some(x=>!['finished','expired','failed','refunded'].includes(x.status))
 if(action!=='check'||!$('#npHistory')){
 box.innerHTML='<form class=stack onsubmit="event.preventDefault();npLoad(\'create\',this.elements.asset.value,Number(this.elements.n.value))"><label>'+t('عملة الإيداع','Deposit asset')+'<select style="display:block;width:100%;background:#10283a;border:1px solid #31566b;border-radius:10px;padding:12px;color:white;font-size:16px;margin-top:6px" name=asset dir=ltr>'+npCodes.map(c=>'<option value="'+c+'">'+npLabels[c]+'</option>').join('')+'</select></label><label>'+t('قيمة الاختبار بالدولار','Test amount in USD')+'<input name=n type=number min=1 max=10000 step=.01 required value="50"></label><button class=cta '+(npCodes.length?'':'disabled')+'>'+t('اختبار الإيداع','Test deposit')+'</button></form><p>'+t('القائمة تعرض العملات المتاحة لحساب الاختبار فقط.','Only available Sandbox assets are listed.')+'</p><div class=logs id=npHistory></div>'
 if(code)box.querySelector('select').value=code
 }
 $('#npHistory').innerHTML='<div class=row>'+t('رصيد الاختبار','Sandbox balance')+fmt(data.total)+'</div>'+data.orders.map(x=>'<div class=row><small>'+new Date(x.date).toLocaleString()+'</small><span dir=ltr>'+npLabels[x.code]+'</span>'+fmt(x.amount)+'<span class=mint>'+states[x.status]+'</span></div>').join('')
 if(active&&attempt<30)npTimer=setTimeout(()=>npLoad('check',null,null,attempt+1),10000)
 if(active&&attempt>=30)msg.textContent=t('اضغط تحديث لمتابعة الطلب.','Refresh to continue checking.')
 }catch{msg.textContent=t('تعذر الاتصال. اضغط تحديث.','Unable to connect. Refresh to retry.')}
 finally{npBusy=false}
}

function wallet(){let logs=s.logs.filter(x=>x.tab==tab)
page.innerHTML='<section><h2>'+t(tab==1?'إيداع عملات اللعبة':'سحب عملات اللعبة',tab==1?'Deposit game coins':'Withdraw game coins')+'</h2><p>'+t('العمليات داخل اللعبة فقط. التحويلات المالية غير متاحة حاليًا.','In-game coins only. Money transfers are currently unavailable.')+'</p>'+methods.map((m,i)=>btn('<span class=group><span class=badge style="background:'+(i?'#0e9988':'#1685ce')+'">'+(i?'₮':'◇')+'</span><span dir=ltr>'+m+' · TON</span></span><small>'+t('الحد الأدنى ','Minimum ')+min()+'</small>','pay('+i+')','method')).join('')+'</section><section class=logs><h3>'+t('سجل العمليات','History')+'</h3>'+(live?btn(t('تحديث','Refresh'),'sync()','gift'):'')+(logs.map(x=>'<div class=row><small>'+new Date(x.at).toLocaleDateString('en-GB')+'</small>'+methods[x.i]+fmt(x.n)+'<span class=mint>'+operationStatus(x.status)+'</span></div>').join('')||'<p>'+t('لا توجد عمليات بعد','No activity yet')+'</p>')+'</section>';npStart()}
function pay(i){show(methods[i]+' · TON','<p>'+t('يتغيّر رصيد اللعبة فقط، ولا تُنقل أموال من المحفظة أو إليها. الحد الأدنى ','Only your game balance changes. No funds move to or from a wallet. Minimum ')+min()+'</p><form onsubmit="event.preventDefault();transfer('+i+')"><label>'+t('عدد العملات','Coins')+'<input id=amt type=number min='+min()+' max=10000 step=.01 required value='+min()+'></label>'+(live&&tab===2?'<p>'+t('يُحجز المبلغ لحين مراجعة الإدارة ويعود لرصيدك عند الرفض.','Coins are reserved pending review and refunded if rejected.')+'</p>':'')+'<p class=gold id=err></p><button class=cta>'+(live&&tab===2?t('إرسال طلب سحب','Request withdrawal'):t('تأكيد تعديل رصيد اللعبة','Confirm game balance change'))+'</button></form>')}
function transfer(i){let n=+$('#amt').value;if(tab==2&&n>s.bal)return $('#err').textContent=t('الرصيد غير كافٍ','Insufficient coins');if(live)return sync(tab==1?'deposit':'withdraw',n,i);s.bal+=tab==1?n:-n;s.logs.unshift({at:tm(),tab,n,i});done(t('تم تحديث رصيد اللعبة','Game balance updated'));setTimeout(()=>{if(tab==1||tab==2)wallet()},5100)}
let bot='',busy=false
async function sync(action='read',n,method){
 if(busy)return
 busy=true
 try{
  const r=await fetch('/game',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({auth:tg.initData,action,n,method,version:s.version})})
  if(!r.ok)throw Error()
  const state=await r.json()
  bot=state.bot
  Object.assign(s,state)
  dlg.close()
  render()
  if(action!='read')toast(action==='withdraw'?t('تم إرسال طلب السحب','Request submitted'):t('تم تحديث الرصيد','Balance updated'))
  if(action=='deposit'||action=='withdraw')setTimeout(()=>{if(tab==1||tab==2)wallet()},5100)
 }catch{
  dlg.close()
  page.innerHTML='<section>'+t('تعذر تحديث البيانات. أعد المزامنة أو افتح اللعبة مجددًا من البوت.','Sync failed. Retry or reopen the game from Telegram.')+btn(t('تحديث','Retry'),'sync()','cta')+'</section>'
 }finally{busy=false}
}
function invites(){let link=bot?'https://t.me/'+bot+'?start='+tg.initDataUnsafe.user.id:location.origin+location.pathname+'?invite='+s.id
page.innerHTML='<section><h2>'+t('ادعُ طاقمك','Invite your crew')+'</h2><div class=stack><div class=row><span>'+coin+' '+fmt(s.ref)+'</span>'+btn(t('جمع المكافآت','Collect rewards'),'reward()','gift',!s.ref)+'</div><div class=row><input id=link dir=ltr readonly value="'+link+'">'+btn(t('نسخ','Copy'),'copyLink()')+'</div><p>'+t('اكسب ٠٫٠٢ عملة لكل صديق تدعوه و١٥٪ من إيداعاته داخل اللعبة.','Earn 0.02 coins per friend and 15% of their in-game deposits.')+'</p>'+(live?btn(t('تحديث','Refresh'),'sync()'):'<small>'+t('افتح اللعبة من تيليجرام لدعوة أصدقائك. المثال هنا محفوظ على جهازك فقط.','Open the game in Telegram to invite friends. This example stays on your device.')+'</small>'+btn(t('مثال لدعوة وإيداع ١٠ عملات','Example invite + 10 coins'),'demo()'))+'</div></section><section class=logs><h3>'+t('سجل الدعوات','Invitations')+'</h3><p>'+t('الصديق • الإيداع • المكافأة','Friend • Deposit • Reward')+'</p>'+(s.friends.map(x=>'<div class=row><small>'+x.date+'</small>#'+x.id+fmt(x.n)+fmt(.02+.15*x.n)+'</div>').join('')||t('لا توجد دعوات بعد','No invitations yet'))+'</section>'}
function demo(){s.friends.unshift({date:day(),id:s.friends.length+1,n:10});s.ref+=1.52;save();render()}
function reward(){if(live)return sync('collect');s.bal+=s.ref;s.ref=0;done(t('تم جمع المكافآت','Rewards added'))}
async function copyLink(){let a=$('#link');a.select();try{await navigator.clipboard.writeText(a.value)}catch{if(!document.execCommand('copy'))return toast(t('انسخ الرابط المحدد','Copy the selected link'))}toast(t('تم النسخ','Copied'))}
if(live){page.textContent=t('جارٍ فتح الميناء…','Loading…');sync()}else{save();render()}
setInterval(tick,250)
