import * as THREE from '/assets/three/three.module.min.js';
import {crystalKoi} from './crystal.js';
import {RoomEnvironment} from '/assets/three/environments/RoomEnvironment.js';

const canvas=document.querySelector('#koi');
const still=matchMedia('(prefers-reduced-motion: reduce)').matches;
const pointer=window.pondPointer;
async function swim(){
  const context=canvas.getContext('webgl2',{alpha:true,antialias:true,powerPreference:'high-performance'});
  if(!context)return;
  const renderer=new THREE.WebGLRenderer({canvas,context,alpha:true,antialias:true,powerPreference:'high-performance'});
  renderer.outputColorSpace=THREE.SRGBColorSpace;
  renderer.toneMapping=THREE.ACESFilmicToneMapping;
  renderer.toneMappingExposure=.89;
  const scene=new THREE.Scene(),camera=new THREE.PerspectiveCamera(30,1,.1,100);
  camera.position.z=10;
  const rig=new THREE.Group(),body=new THREE.Group();
  scene.add(rig);rig.add(body);
  const env=new RoomEnvironment(),pmrem=new THREE.PMREMGenerator(renderer);
  scene.environment=pmrem.fromScene(env,.04).texture;
  env.dispose();pmrem.dispose();
  const key=new THREE.DirectionalLight(0xffc8f0,1.6),rim=new THREE.DirectionalLight(0x8c7bff,2.8);
  key.position.set(3,5,6);rim.position.set(-5,-1,-4);
  scene.add(key,rim,new THREE.HemisphereLight(0xc6b2ff,0x2a1c80,.7));
  const phase={value:0},amplitude={value:still?0:.07};
  crystalKoi(body,phase,amplitude);
  // Section anchors are stable offsets, independent of reveal transforms.
  const fh=20*Math.tan(Math.PI/12);
  let poses,positions,current,last=0,lastY=scrollY,velocity=0,time=0;
  function resize(){
    const h=innerHeight,w=innerWidth;
    camera.aspect=w/h;camera.updateProjectionMatrix();
    renderer.setPixelRatio(Math.min(devicePixelRatio,2));renderer.setSize(w,h,false);
    const top=id=>document.querySelector('#'+id).offsetTop;
    positions=[0,top('studio')+.2*h,top('dash')+document.querySelector('#dash').offsetHeight*.5-.5*h,
      top('packs')+.3*h,top('uses')+.3*h,Math.min(top('end'),document.documentElement.scrollHeight-h)];
    poses=[[.065,.09,.665,.18,-.92,.05],[-.66,-.6,.42,.5,.2,-.1],[.5,-.5,.46,-.35,.32,.1],
      [.4,-.78,.5,.55,-.05,.08],[-.42,-.42,.6,3,.12,-.06],[-.7,.56,.48,.3,-.14,.05]];
    if(w>820&&w/h<1.34)poses[0]=[.24,.16,.59,.18,-.92,.05];
    if(w<=820){
      const mobile=[[.12,.38,.46],[.42,-.72,.3],[-.35,-.74,.3],[.38,-.74,.3],[-.3,-.76,.32],[.3,-.74,.32]];
      poses.forEach((p,i)=>p.splice(0,3,...mobile[i]));
      if(h<800){
        poses[0][1]+=(800-h)*.0006;
        poses[0][2]=Math.max(.29,.46-(800-h)*.001);
      }
    }
    current=pose(scrollY);
    if(still)render(performance.now());
  }
  function pose(y){
    const i=positions.findIndex(p=>p>y);
    if(i<0)return poses.at(-1).slice();
    if(!i)return poses[0].slice();
    const f=(y-positions[i-1])/(positions[i]-positions[i-1]);
    const t=f<.5?4*f*f*f:1-(-2*f+2)**3/2;
    return poses[i-1].map((v,j)=>v+(poses[i][j]-v)*t);
  }
  function render(now){
    const dt=Math.max(.0001,Math.min(.05,(now-last)/1000));last=now;
    const y=scrollY,target=pose(y),k=still?1:1-Math.exp(-3.2*dt);
    for(let i=0;i<6;i++)current[i]+=(target[i]-current[i])*k;
    if(!still){
      velocity+=((y-lastY)/dt-velocity)*.1;lastY=y;
      const faster=Math.min(Math.abs(velocity)/1800,1.4);
      time+=dt;phase.value+=dt*(1+faster);amplitude.value=.07+.03*faster;
      const ease=1-Math.exp(-10*dt);
      camera.rotation.y+=(-pointer.tx*.01745-camera.rotation.y)*ease;
      camera.rotation.x+=(pointer.ty*.01745-camera.rotation.x)*ease;
    }
    const [x,v,s,yaw,pitch,roll]=current;
    rig.position.set(x*fh*camera.aspect/2,(v+Math.sin(.9*time)*.018)*fh/2,0);
    rig.rotation.set(roll+Math.sin(.7*time)*.04,yaw+Math.sin(.5*time)*.06,pitch);
    body.scale.setScalar(s*fh);renderer.render(scene,camera);
  }
  resize();
  addEventListener('resize',resize);
  new ResizeObserver(resize).observe(document.querySelector('main'));
  if(still)addEventListener('scroll',()=>render(performance.now()),{passive:true});
  else {
    const visible=()=>renderer.setAnimationLoop(document.hidden?null:render);
    document.addEventListener('visibilitychange',visible);
    visible();
  }
  canvas.style.opacity=1;
}
swim().catch(()=>{canvas.hidden=true});
