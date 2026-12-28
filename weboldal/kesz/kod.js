const $ = s => document.querySelector(s);
const nyelv = document.documentElement.lang;
const szam = (x, t = 0) => new Intl.NumberFormat(nyelv, { minimumFractionDigits: t, maximumFractionDigits: t }).format(x);

$("#nyelv").addEventListener("change", ev => {
  const cel = ev.target.value;
  try { localStorage.setItem("nyelv", cel.split("/")[1]); } catch {}
  location.href = cel + location.hash;
});

// Képkockaidők mérése adott ideig; minden új értéknél szól.
function mer(ms, kozben = () => {}) {
  return new Promise(kesz => {
    const idok = [];
    let elozo, kezdet;
    const lep = t => {
      if (elozo !== undefined && t > elozo) { idok.push(t - elozo); kozben(idok); }
      kezdet ??= t;
      elozo = t;
      if (t - kezdet < ms) requestAnimationFrame(lep); else kesz(idok);
    };
    requestAnimationFrame(lep);
  });
}
const kozep = t => [...t].sort((a, b) => a - b)[t.length >> 1];

const nyugodt = matchMedia("(prefers-reduced-motion: reduce)").matches;

// Vászon éles pixelekkel; a rajzoló CSS-képpontban számol.
function lap(v) {
  const d = Math.min(devicePixelRatio || 1, 2), w = v.clientWidth, h = v.clientHeight, r = v.getContext("2d");
  if (v.width !== Math.round(w * d) || v.height !== Math.round(h * d)) { v.width = Math.round(w * d); v.height = Math.round(h * d); }
  r.setTransform(d, 0, 0, d, 0, 0);
  r.clearRect(0, 0, w, h);
  return [r, w, h];
}

// Nyitókép: minden tű egy képkocka. Kapkodva indul, balról jobbra egyenletessé áll be,
// a mutató felborzolja, aztán visszarendeződik. Nyugalomban nem rajzol.
const mezo = $("#mezo");
if (mezo) {
  const SOROK = 22, simit = x => { x = Math.min(1, Math.max(0, x)); return x * x * (3 - 2 * x); };
  const veletlen = n => { const x = Math.sin(n * 127.1) * 43758.5453; return x - Math.floor(x); };
  let tuk = [], W = 0, H = 0, kezdet = 0, elozo = 0, jar = false, lathato = true, mutato = null, fazis = 0;

  function epit() {
    W = mezo.clientWidth; H = mezo.clientHeight; tuk = [];
    const keskeny = W < 760, horizont = keskeny ? H - 250 : H * .6, koz = keskeny ? 34 : 48;
    for (let s = SOROK - 1; s >= 0; s--) {
      const z = 1 + (s / (SOROK - 1)) ** 1.5 * 6, y = horizont + (H - horizont) / z * 1.02, db = Math.ceil(W * z / koz / 2);
      const sor = { z, tuk: [] };
      for (let i = -db; i <= db; i++) {
        const x = W / 2 + (i + (s % 2) / 2) * koz / z;
        const hely = keskeny ? .34 : .16 + .84 * simit((x / W - .44) / .24);
        sor.tuk.push({ x, y, hely, n: s * 977 + i, e: 0 });
      }
      tuk.push(sor);
    }
  }
  function rajz(most) {
    const [r] = lap(mezo), t = most - kezdet, dt = Math.min(50, most - elozo);
    elozo = most;
    let mozog = t < 4200;
    const lepes = Math.floor(t / 95), feled = Math.exp(-dt / 420);
    fazis += dt * .00045 * (mozog ? 1 : .6);
    r.lineCap = "round";
    for (const { z, tuk: sor } of tuk) {
      const nyugvo = new Path2D(), eles = new Path2D(), fej = Math.max(1, 2.6 / Math.sqrt(z));
      for (const p of sor) {
        const rend = nyugodt ? 1 : simit((t - 500 - Math.max(0, p.x / W) * 2400) / 800);
        if (mutato) {
          const d = Math.hypot(p.x - mutato.x, (p.y - mutato.y) * 1.6);
          if (d < 150) p.e = Math.max(p.e, (1 - d / 150) ** 2);
        }
        const kusza = rend < 1 ? veletlen(p.n + lepes * 31) ** 5 * 1.9 * p.hely : 0;
        const hullam = .17 + .06 * Math.sin(p.x * z * .006 + z * 1.7 + fazis * 3);
        const v = hullam * rend + (hullam * .6 + kusza) * (1 - rend) + p.e * .62;
        const m = v * H * .44 / z;
        const ut = kusza * (1 - rend) > .3 || p.e > .25 ? eles : nyugvo;
        ut.moveTo(p.x, p.y);
        ut.lineTo(p.x, p.y - m);
        p.e = p.e > .004 ? p.e * feled : 0;
        if (p.e) mozog = true;
      }
      const f = Math.min(1, 1.25 / z + .1);
      r.lineWidth = fej;
      r.strokeStyle = `rgb(${146 * f | 0} ${78 * f | 0} ${244 * f | 0})`;
      r.stroke(nyugvo);
      r.strokeStyle = `rgb(${70 + 165 * f | 0} ${35 + 175 * f | 0} ${150 + 105 * f | 0})`;
      r.stroke(eles);
    }
    mutato = null;
    jar = mozog && lathato && !nyugodt;
    if (jar) requestAnimationFrame(rajz);
  }
  const indit = () => { if (!jar && lathato) { jar = true; elozo = performance.now(); requestAnimationFrame(rajz); } };
  epit();
  kezdet = performance.now();
  indit();
  new IntersectionObserver(([x]) => { lathato = x.isIntersecting; if (lathato) indit(); }).observe(mezo);
  mezo.parentElement.addEventListener("pointermove", ev => {
    if (nyugodt) return;
    const b = mezo.getBoundingClientRect();
    mutato = { x: ev.clientX - b.left, y: ev.clientY - b.top };
    indit();
  });
  addEventListener("resize", () => { if (mezo.clientWidth !== W || mezo.clientHeight !== H) { epit(); indit(); } });

  mer(3000).then(t => {
    if (t.length <= 60) return;          // háttérben futó lapon nincs értelmes mérés
    const k = kozep(t), p = $("#kijelzom");
    p.textContent = p.dataset.minta.replace("{hz}", szam(1000 / k)).replace("{ms}", szam(k, 1));
  });
}

// Egyszer lefut, amikor az elem először a képernyőre ér.
function eloszor(elem, tedd) {
  const figyelo = new IntersectionObserver(([x]) => { if (x.isIntersecting) { figyelo.disconnect(); tedd(); } }, { threshold: .5 });
  figyelo.observe(elem);
}

// Visszavonás-bemutató
const proba = $("#proba");
if (proba) {
  const gomb = $("#valto");
  let hozzanyult = false;
  const allit = be => {
    proba.classList.toggle("be", be);
    gomb.textContent = be ? gomb.dataset.vissza : gomb.dataset.be;
    for (const e of proba.querySelectorAll(".ertek")) { e.children[0].ariaHidden = be; e.children[1].ariaHidden = !be; }
  };
  gomb.addEventListener("click", () => { hozzanyult = true; allit(!proba.classList.contains("be")); });
  eloszor(proba, () => setTimeout(() => { if (!hozzanyult) allit(true); }, 500));
}

// Két sáv, azonos képkockaszám: 4 másodperc alatt 240 kocka, a felsőben fél másodpercenként egy késik.
const savok = [...document.querySelectorAll("[data-sav]")];
if (savok.length) {
  const HOSSZ = 4000, kesok = [140, 90, 180, 110, 160, 80, 190, 120];
  const sorozat = { egyenletes: Array(240).fill(HOSSZ / 240),
    egyenetlen: kesok.flatMap((k, i) => Array.from({ length: 30 }, (_, j) => j === (i * 11 + 9) % 30 ? k : (500 - k) / 29)) };
  const rajzol = t => savok.forEach(v => {
    const [r, w, h] = lap(v), idok = sorozat[v.dataset.sav], veg = w - 44, ut = new Path2D(), nyom = new Path2D();
    const ritkit = Math.max(6, Math.ceil(240 * 26 / w));   // keskeny képernyőn se folyjanak össze
    let ido = 0, x = 0, db = 0;
    const jel = (hova, bal) => { for (const d of [0, 16]) { hova.moveTo(bal + d, 12); hova.lineTo(bal + d + 20, 32); hova.lineTo(bal + d, 52); } };
    for (const k of idok) {
      if (ido + k > t + .01) break;
      ido += k;
      x = ido / HOSSZ * veg;
      ut.rect(x, h - Math.min(k / 190, 1) * 56, Math.max(1.5, w / 640), Math.min(k / 190, 1) * 56);
      if (++db % ritkit === 0) jel(nyom, x);
    }
    r.lineWidth = 6; r.lineJoin = r.lineCap = "round";
    r.fillStyle = "#cdbcff"; r.fill(ut);
    r.strokeStyle = "rgb(255 255 255 / .16)"; r.stroke(nyom);
    const elso = new Path2D(); jel(elso, x);
    r.strokeStyle = "#fff"; r.stroke(elso);
  });
  const gomb = $("#ujra");
  let vege = true;
  const jatszik = () => {
    if (nyugodt) return rajzol(HOSSZ);
    gomb.disabled = true;
    vege = false;
    const kezd = performance.now();
    const lep = most => {
      const t = Math.min(HOSSZ, Math.max(0, most - kezd));
      rajzol(t);
      if (t < HOSSZ) requestAnimationFrame(lep); else { gomb.disabled = false; vege = true; }
    };
    requestAnimationFrame(lep);
  };
  gomb.hidden = nyugodt;
  gomb.addEventListener("click", jatszik);
  rajzol(nyugodt ? HOSSZ : 0);
  let volt = nyugodt;
  eloszor(savok[1], () => { volt = true; jatszik(); });
  addEventListener("resize", () => { if (vege) rajzol(volt ? HOSSZ : 0); });
}

// A géptest élő grafikonja: képkockaidők
function grafikon(idok) {
  const [r, w, h] = lap($("#grafikon"));
  r.fillStyle = "#2a2831";
  r.fillRect(0, h - 1, w, 1);
  if (idok.length < 2) return;
  const k = kozep(idok), hossz = Math.max(5000, idok.reduce((a, b) => a + b, 0)), oszlop = [];
  let ido = 0;
  for (const v of idok) {                 // egy oszlop 4 képpont, a benne lévő leghosszabb kockával
    const i = Math.floor(ido / hossz * w / 4);
    oszlop[i] = Math.max(oszlop[i] || 0, v);
    ido += v;
  }
  oszlop.forEach((v, i) => {
    const m = Math.min(1, v / k / 3) * h;
    r.fillStyle = v > k * 2 ? "#e6deff" : "#7547f0";
    r.fillRect(i * 4, h - m, 3, m);
  });
}
if ($("#grafikon")) grafikon([]);

function videokartya() {
  const gl = document.createElement("canvas").getContext("webgl");
  if (!gl) return null;
  const b = gl.getExtension("WEBGL_debug_renderer_info");
  const nev = String(gl.getParameter(b ? b.UNMASKED_RENDERER_WEBGL : gl.RENDERER));
  gl.getExtension("WEBGL_lose_context")?.loseContext();
  const m = nev.match(/^ANGLE \([^,]+, (.+?)(?: \(0x|,| Direct3D| vs_)/);
  return m ? m[1] : nev;
}

$("#teszt")?.addEventListener("click", async ev => {
  const gomb = ev.currentTarget, itelet = $("#itelet"), nincs = $(".meres").dataset.nincs;
  const ir = (k, v) => { $(`[data-ertek=${k}]`).textContent = v || nincs; };
  gomb.disabled = true;
  itelet.textContent = "";
  ir("szal", navigator.hardwareConcurrency && szam(navigator.hardwareConcurrency));
  ir("mem", navigator.deviceMemory && `≥ ${szam(navigator.deviceMemory)} GB`);
  ir("gpu", videokartya());
  const d = devicePixelRatio || 1;
  ir("kijelzo", `${Math.round(screen.width * d)} × ${Math.round(screen.height * d)}`);
  let utolso = 0;
  const idok = await mer(5000, t => {
    grafikon(t);
    const most = performance.now();
    if (t.length > 10 && most - utolso > 250) { utolso = most; ir("hz", `${szam(1000 / kozep(t))} Hz`); }
  });
  gomb.disabled = false;
  if (idok.length < 10) { ir("hz"); ir("kocka"); itelet.textContent = itelet.dataset.akadt; return; }
  const k = kozep(idok), hosszu = Math.max(...idok);
  ir("hz", `${szam(1000 / k)} Hz`);
  ir("kocka", `${szam(hosszu, 1)} ms`);
  itelet.textContent = hosszu > k * 3 ? itelet.dataset.akadt : 1000 / k < 66 ? itelet.dataset.lassu : itelet.dataset.jo;
});
