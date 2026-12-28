// A gyökéroldal a megjegyzett vagy a böngésző szerinti nyelvre visz.
const NY = ["hu", "en", "de", "es", "fr", "pl", "it", "pt", "ro", "cs", "tr", "ru", "sk", "uk", "zh"];
let valasztott = null;
try { valasztott = localStorage.getItem("nyelv"); } catch {}
const jelolt = [valasztott, ...navigator.languages.map(n => n.slice(0, 2).toLowerCase())];
location.replace((jelolt.find(n => NY.includes(n)) || "en") + "/");
