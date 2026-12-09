(function(){
var COLORS=[null,['#D9E2EC',1],['#8DA2B8',1],['#5B8DB8',.95],['#5B8DB8',.55],['#5B8DB8',.26],['#FF4F00',1],['#3FB27F',1],['#3E5675',1],['#FF4F00',.4],['#D9E2EC',.62],['#FF4F00',.7]];
var FOG=1,MIST=2,TH=3,TM=4,TL=5,OR=6,OK=7,DIM=8,ORF=9,FOGS=10,ORM=11;
var RAMP=' .:-=+*#%@';
function hash(a,b){var n=Math.sin(a*127.1+b*311.7)*43758.5453;return n-Math.floor(n);}
function Ship(canvas,opts){
  this.c=canvas;this.x=canvas.getContext('2d');this.o=opts||{};this.resize();
}
Ship.prototype.resize=function(){
  var r=this.c.getBoundingClientRect(),d=Math.min(window.devicePixelRatio||1,2);
  this.W=Math.max(1,r.width);this.H=Math.max(1,r.height);
  this.c.width=Math.round(this.W*d);this.c.height=Math.round(this.H*d);this.x.setTransform(d,0,0,d,0,0);
  var walk=this.o.mode==='walk',small=this.W<(walk?900:1100);
  // Pixels on the left that copy occupies; the ship shrinks until it clears them.
  this.reserve=(!small&&this.o.reserve)?Math.max(0,this.o.reserve()):0;
  var fs=small?(walk?(this.W<480?9:12):13):(walk?Math.max(10,Math.min(15,Math.floor(this.H/(40*1.18)))):14);
  for(;;){this.layout(fs,walk,small);if(small||fs<=10||(this.cx-this.half-this.extra-1)*this.cw>=this.reserve)break;fs--;}
  this.grid=[];this.gcol=[];this.stars=null;this.painted=false;
};
Ship.prototype.layout=function(fs,walk,small){
  this.fs=fs;this.x.font=fs+'px "JetBrains Mono",ui-monospace,monospace';
  this.cw=this.x.measureText('M').width||fs*.6;this.chh=Math.round(fs*1.18);
  this.cols=Math.ceil(this.W/this.cw)+1;this.rows=Math.ceil(this.H/this.chh)+1;
  this.slots=this.cols<84?4:6;this.bw=this.cols<56?7:(!walk&&this.cols>150?10:9);this.extra=this.cols<84?5:9;
  this.half=Math.floor(this.slots*(this.bw+1)/2);
  var span=this.half+this.extra;
  if(small)this.cx=Math.floor(this.cols*.5);
  else this.cx=Math.min(Math.max(Math.floor(this.cols*(walk?.64:.72)),Math.ceil(this.reserve/this.cw)+span+2),this.cols-span-4);
  if(walk)this.dr=Math.max(21,Math.floor(this.rows*(small?.38:.6)));
  else this.dr=small?this.rows-Math.max(9,Math.floor(this.rows*.16)):Math.floor(this.rows*.64);
};
Ship.prototype.clear=function(){var R=this.rows,C=this.cols;this.grid=new Array(R);this.gcol=new Array(R);for(var r=0;r<R;r++){this.grid[r]=new Array(C).fill(' ');this.gcol[r]=new Uint8Array(C);}};
Ship.prototype.sky=function(){if(this.stars)return this.stars;var out=[];for(var r=0;r<this.rows;r++)for(var c=0;c<this.cols;c++){var h=hash(r,c);if(h>.993)out.push([r,c,h>.998?'+':'.']);}this.stars=out;return out;};
Ship.prototype.put=function(r,c,ch,ci){r=Math.round(r);c=Math.round(c);if(r<0||c<0||r>=this.rows||c>=this.cols)return;this.grid[r][c]=ch;this.gcol[r][c]=ch===' '?0:ci;};
Ship.prototype.text=function(r,c,s,ci){for(var i=0;i<s.length;i++)this.put(r,c+i,s[i],ci);};
Ship.prototype.slotX=function(s){return this.cx-this.half+s*(this.bw+1);};
Ship.prototype.tierY=function(k){return this.dr-1-3*k-2;};
Ship.prototype.present=function(s,k){if(k<2)return true;var top=this.slots===6?[0,2,3,5]:[1,2];return top.indexOf(s)>=0;};
Ship.prototype.topTier=function(s){return this.present(s,2)?2:1;};
Ship.prototype.box=function(y,x,kind,st,t){
  var w=this.bw,inner=w-2,i,ci,fill;
  if(kind==='foreign'){
    for(i=0;i<w;i++){this.put(y,x+i,i===0||i===w-1?'.':'-',MIST);this.put(y+2,x+i,i===0||i===w-1?"'":'-',MIST);}
    this.put(y+1,x,':',MIST);this.put(y+1,x+w-1,':',MIST);this.text(y+1,x+1,'theirs'.slice(0,inner),MIST);return;}
  ci=kind==='active'?(st.activeGrey?DIM:OR):(kind==='alt'?FOGS:MIST);
  if(kind==='active'&&st.flicker){if(hash(Math.floor(t*30),x)>.5)return;ci=hash(Math.floor(t*20),y)>.5?OR:FOG;}
  for(i=0;i<w;i++)this.put(y,x+i,i===0||i===w-1?'.':'-',ci);
  for(i=0;i<w;i++)this.put(y+2,x+i,i===0||i===w-1?"'":'-',ci);
  this.put(y+1,x,'|',ci);this.put(y+1,x+w-1,'|',ci);
  var hum=kind==='active'&&st.hum&&!st.activeGrey;
  for(i=1;i<w-1;i++){
    if(kind==='active'&&!st.activeGrey){fill=(i%2)?'#':(hum?(Math.sin(t*4+i*.7)>0?'%':':'):':');}
    else fill=(i%2)?':':'|';
    this.put(y+1,x+i,fill,ci);}
};
Ship.prototype.draw=function(st,t){
  var x=this.x,R=this.rows,C=this.cols,r,c;
  var cx0=this.cx;this.cx=cx0+Math.round(st.sail||0);
  var calm=this.o.mode==='walk',dr=this.dr,wl=dr+5,half=this.half,hw=half+this.extra;
  // Rows above the waterline are static in the hero; partial repaint keeps ambient frames under the 4 ms canvas budget.
  var partial=!!st.partial&&this.painted;
  if(partial){for(r=wl;r<R;r++){this.grid[r].fill(' ');this.gcol[r].fill(0);}}else this.clear();
  if(!partial)for(i=0;i<this.sky().length;i++){var star=this.sky()[i];if(star[0]<wl-1)this.put(star[0],star[1],star[2],DIM);}
  for(r=wl+1;r<R;r++){var dp=r-wl;for(c=0;c<C;c++){
    var v=Math.sin(c*.17+t*1.05+dp*.85)+Math.sin(c*.05-t*.6+dp*.3)*.8;
    if(v<-1.1)continue;var k=Math.max(1,Math.min(calm?5:9,Math.floor((v+2)/3.8*6+(dp<3?(calm?1:2):0))));
    this.put(r,c,RAMP[k],calm?(dp<3?TM:TL):(dp<4?TH:(dp<11?TM:TL)));}}
  if(st.wake){for(r=wl;r<wl+4;r++){var len=26+(r-wl)*8;for(c=this.cx+hw;c<Math.min(C,this.cx+hw+len);c++){if(hash(r,c+Math.floor(t*8))>.45)this.put(r,c,(r-wl)%2?'~':'-',(c-this.cx-hw)<len*.5?FOGS:TM);}}}
  var tk=st.ticker||'',off=Math.floor(t*7);
  if(tk){for(c=0;c<C;c++){this.put(wl,c,tk[(c+off)%tk.length],TH);}}
  var aS=st.activeSlot,aT=this.topTier(aS),ax=this.slotX(aS);
  if(st.activeOn&&!st.activeGrey){for(r=wl+1;r<wl+5;r++)for(c=ax;c<ax+this.bw;c++){if(hash(r,c+Math.floor(t*5))>.55)this.put(r,c,'~',ORF);}}
  if(!partial&&st.dock){var de=Math.max(4,this.cx-hw-14);for(c=0;c<de;c++){this.put(dr+2,c,'=',MIST);if(c%6===2){this.put(dr+3,c,'|',DIM);this.put(dr+4,c,'|',DIM);}}}
  if(!partial)for(var i=0;i<5;i++){var hh=hw-i*2,y=dr+i;for(c=this.cx-hh;c<=this.cx+hh;c++){
    var ch=c===this.cx-hh?'\\':(c===this.cx+hh?'/':(i===0?'=':(i===2&&(c%4===0)?'o':((c+i)%2===0?':':'.'))));this.put(y,c,ch,i===0?FOG:(c===this.cx-hh||c===this.cx+hh?FOG:DIM));}}
  if(!partial&&st.hullName)this.text(dr+2,this.cx-hw+5,st.hullName,FOGS);
  var wx=this.cx+half+2,ww=Math.min(7,hw-half-2);
  if(!partial)for(r=dr-5;r<dr;r++)for(c=wx;c<wx+ww;c++){var edge=r===dr-5||c===wx||c===wx+ww-1;var win=r===dr-3&&!edge&&c%2===0;this.put(r,c,edge?(r===dr-5?'_':'|'):(win?'o':' '),win?(st.lights?FOG:DIM):MIST);}
  if(!partial){this.put(dr-6,wx+2,'|',DIM);this.put(dr-7,wx+2,'+',st.lights?OR:DIM);}
  var tx=this.cx-half-3,top=this.tierY(2)-7;
  if(!partial&&st.crane){for(r=top;r<dr;r++)this.put(r,tx,(r%2)?'H':'|',DIM);for(c=tx;c<=ax+Math.floor(this.bw/2);c++)this.put(top,c,c===tx?'+':'=',DIM);}
  if(!partial)for(var k=0;k<3;k++)for(var s=0;s<this.slots;s++){
    if(!this.present(s,k))continue;var isTop=k===this.topTier(s),yy=this.tierY(k),xx=this.slotX(s);
    if(s===aS&&isTop){continue;}
    var kind=((s*3+k)%4===0)?'alt':'norm';
    if(st.foreign&&((s===0&&k===1)||(s===this.slots-1&&k===0)))kind='foreign';
    var lift=(isTop&&st.hover===s)?1:0;this.box(yy-lift,xx,kind,st,t);}
  var ay=this.tierY(aT)-Math.round((st.lift||0)+((st.hover===aS)?1:0));
  if(!partial&&st.activeVisible!==false){
    if(st.crane&&(st.lift||0)>0.3){for(r=top+1;r<ay;r++)this.put(r,ax+Math.floor(this.bw/2),'|',FOG);this.put(ay-1,ax+Math.floor(this.bw/2),'J',FOG);}
    this.box(ay,ax,'active',st,t);
  }
  var lab=st.label;if(!partial&&lab)this.text(ay-1,ax,lab,st.labelColor||OR);
  if(!partial&&st.ceiling){var cr=this.tierY(2)-4,c0=this.cx-half-1,c1=this.cx+half+1,locked=st.ceiling==='locked';
    for(c=c0;c<=c1;c++)this.put(cr,c,locked?'=':((c%2)?'-':' '),locked?OR:MIST);
    this.text(cr-1,c0,'cap $'+(st.cap||1).toFixed(2)+'/h'+(locked?'  locked':''),locked?OR:MIST);}
  if(!partial&&st.bids){for(i=0;i<st.bids.length;i++){var b=st.bids[i];var a=Math.min(1,Math.max(0,(st.bidP||1)*1.6-i*.12))*(st.bidFade==null?1:st.bidFade);if(a<=0)continue;
    var by=this.tierY(2)-10+b.r+Math.round((1-a)*3),bx=this.cx+b.c;var over=b.v>(st.cap||1);
    this.text(by,bx,'$'+b.v.toFixed(2),over?DIM:(b.win?OR:FOG));}}
  if(!partial&&st.crates){var n=st.crates.n,p=st.crates.p,back=st.crates.back,dx0=Math.min(C-20,this.cx+hw+4);
    for(i=0;i<n;i++){var q=Math.min(1,Math.max(0,p*1.7-i*.14));if(back)q=1-q;if(q<=0&&!back)continue;if(q>=1&&!back)continue;if(back&&q<=0){this.text(dr+1,dx0+i*4,'[#]',FOG);continue;}
      var px=dx0+(ax+2-dx0)*q,py=dr+1+(ay+1-dr-1)*q-Math.sin(q*Math.PI)*6;this.text(py,px,'[#]',FOG);}}
  if(!partial&&st.okText)this.text(ay-1,ax+this.bw+1,st.okText,OK);
  if(!partial&&st.side)this.text(ay+1,ax+this.bw+1,st.side,st.sideColor||OR);
  if(!partial&&st.scan!=null&&st.scan>=0){var sc=Math.round(this.cx-hw+st.scan*hw*2);for(r=this.tierY(2)-2;r<dr+5;r++)this.put(r,sc,'|',TH);}
  var firstRow=partial?wl:0;
  x.clearRect(0,firstRow*this.chh,this.W,this.H-firstRow*this.chh);x.textBaseline='top';x.font=this.fs+'px "JetBrains Mono",ui-monospace,monospace';
  for(r=firstRow;r<R;r++){
    var row=this.gcol[r],mask=0;
    for(c=0;c<C;c++)mask|=1<<row[c];
    for(var ci=1;ci<COLORS.length;ci++){
      if(!(mask&(1<<ci)))continue;
      var line='';
      for(c=0;c<C;c++)line+=row[c]===ci?this.grid[r][c]:' ';
      x.fillStyle=COLORS[ci][0];x.globalAlpha=COLORS[ci][1];
      x.fillText(line,0,r*this.chh);
    }
  }
  x.globalAlpha=1;this.cx=cx0;this.painted=true;
};
Ship.prototype.hit=function(px,py){
  var c=px/this.cw,r=py/this.chh;
  for(var s=0;s<this.slots;s++){var xx=this.slotX(s);if(c>=xx-.5&&c<xx+this.bw+.5){var tt=this.topTier(s);var y0=this.tierY(tt)-1;if(r>=y0-1&&r<=this.dr+1)return s;}}
  return -1;
};
Ship.color={fog:FOG,mist:MIST,tide:TH,orange:OR,ok:OK,dim:DIM,orangeSoft:ORF,fogSoft:FOGS,orangeMuted:ORM};
window.Ship=Ship;
})();