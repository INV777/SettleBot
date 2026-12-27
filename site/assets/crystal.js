// The fish faces +X. The tail, fins and barbels are in the same local coordinates as the body,
// so the traveling wave passes continuously through all of them.
import * as T from '/assets/three/three.module.min.js';

export function crystalKoi(body,phase,amplitude){
  const tau=2*Math.PI;
  function surface(geometry,options) {
    const material=new T.MeshPhysicalMaterial({
      side:T.DoubleSide,clearcoat:1,clearcoatRoughness:.12,metalness:.26,roughness:.26,
      iridescence:.84,iridescenceThicknessRange:[180,580],iridescenceIOR:1.48,
      envMapIntensity:.45,flatShading:true,...options
    });
    material.onBeforeCompile=shader=>{
      shader.uniforms.phase=phase;
      shader.uniforms.amplitude=amplitude;
      shader.vertexShader='uniform float phase, amplitude;\n'+shader.vertexShader.replace('#include <begin_vertex>',`
        vec3 transformed=position;
        float tail=clamp((.39-position.x)/.92,0.,1.);
        float wave=position.x*5.8-phase*4.5;
        transformed.z+=sin(wave)*amplitude*(.04+1.6*tail*tail);
        transformed.y+=cos(wave*.67)*amplitude*(.22*tail+.04);
        transformed.x+=.014*tail*tail*sin(phase*4.5);
      `);
    };
    body.add(new T.Mesh(geometry,material));
  }
  function grid(n,m,point,shade,material) {
    const xyz=[],rgb=[];
    function vertex(a,b) {
      const u=a/n,v=b/m;
      xyz.push(...point(u,v,a,b));
      const color=shade(u,v,a,b);
      rgb.push(color.r,color.g,color.b);
    }
    for(let a=0;a<n;a++)for(let b=0;b<m;b++) {
      vertex(a,b);vertex(a+1,b);vertex(a+1,b+1);
      vertex(a,b);vertex(a+1,b+1);vertex(a,b+1);
    }
    const g=new T.BufferGeometry();
    g.setAttribute('position',new T.Float32BufferAttribute(xyz,3));
    g.setAttribute('color',new T.Float32BufferAttribute(rgb,3));
    g.computeVertexNormals();
    surface(g,{vertexColors:true,...material});
  }
  // Rings taper quickly at the lips, more slowly toward the narrow peduncle.
  const knots=[[-.25,.013,-.002],[-.21,.025,0],[-.16,.032,.002],[-.09,.053,.006],
    [.015,.082,.009],[.10,.098,.009],[.18,.106,.006],[.25,.101,.002],
    [.32,.084,-.004],[.38,.063,-.009],[.428,.035,-.016],[.445,.010,-.022],[.449,0,-.021]];
  const lilac=new T.Color(0x5935cd),blue=new T.Color(0x1965db),blush=new T.Color(0xff83cf);
  function ring(u,v,a) {
    const j=u*(knots.length-1),k=Math.min(knots.length-2,Math.floor(j));
    const [x,r,h]=knots[k].map((p,i)=>p+(knots[k+1][i]-p)*(j-k));
    const t=tau*(v+(a%2)/48);
    return [x,h+r*Math.sin(t),r*.82*Math.cos(t)];
  }
  grid(36,24,ring,(u,v,a,b)=>{
    const mottling=Math.sin(u*17+Math.sin(tau*v*3)*1.7)+.45*Math.sin(v*22+u*27);
    const glint=.58+.39*Math.sin(a*16.1+Math.cos((b%24)*8.8)*321);
    return lilac.clone().lerp(blue,.32+.24*Math.sin(tau*v))
      .lerp(blush,.22+.5*Math.max(0,mottling)).lerp(new T.Color(0xfff6fc),.03+glint*.14).multiplyScalar(glint);
  },{emissive:0x351a81,emissiveIntensity:.25});
  const veil={transparent:true,opacity:.79,depthWrite:false,emissive:0x742fd8,emissiveIntensity:.25};
  const silk=(u,v,a,b)=>lilac.clone().lerp(blush,.27+u*.66)
    .lerp(new T.Color(0xf6fcff),.15+.32*Math.cos(b*Math.PI)**2*u+.22*Math.cos(b*2.2));
  for(const side of [-1,1]) {
    // Forked, slightly ribbed tail with a curved leading edge.
    grid(18,15,(u,v)=>[
      -.185-u*(.235+.104*v+.018*Math.sin(v*tau)),
      side*(.014*(1-u)*(2*v-1)+u*(.004+.2*v)+.04*Math.sin(u*Math.PI)*v),
      .011*Math.sin(v*tau*4)*u+.028*Math.sin(u*3.8)*side
    ],silk,veil);
    for(const [x,y,z,length,width] of [[.227,-.026,.071,.228,.14],[.007,-.035,.05,.153,.086]]) {
      grid(12,12,(u,v)=>[
        x-u*length*(.74+.26*Math.sin(v*Math.PI))+.029*(v-.5),
        y+u*(v-.62)*width-.024*Math.sin(u*Math.PI),
        side*(z+width*u*(.53+.5*v)+.024*Math.sin(u*3.1)+.005*u*Math.sin(v*26))
      ],silk,veil);
    }
    // A gold iris, onyx pupil and small catchlight sit against each side of the head.
    for (const [radius,dx,dy,z,color] of [[.017,0,0,.050,0xf5b981],[.012,.002,0,.060,0x1e1239],[.004,.006,.004,.071,0xfffbfa]]) {
      const g=new T.SphereGeometry(radius,12,9).translate(.376+dx,.005+dy,z*side);
      surface(g,{color,metalness:.12,roughness:.18,flatShading:false});
    }
    const curve=new T.CatmullRomCurve3([[.419,-.022,.023],[.446,-.033,.034],[.457,-.054,.048],[.452,-.064,.056]]
      .map(([x,y,z])=>new T.Vector3(x,y,z*side)));
    surface(new T.TubeGeometry(curve,12,.0016,5,false),{color:0xffd1e6});
  }
  grid(16,6,(u,v)=>[.2-.35*u-.064*v,.09-.051*u+v*(.018+.064*Math.sin(u*Math.PI)),.01*Math.sin(u*13)*v],silk,veil);
}
