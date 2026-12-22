// Sprachnamen fuer ";tr <sprache> text" -> chat_langs.json (seit 2.9.2-dev2).
// Aufruf: node setup/make_chat_langs.js   (Node mit vollem ICU, holt die Sprachliste von Google Translate)
const fs = require('fs'), path = require('path');
const APP = ['en', 'de', 'pl', 'fr', 'es', 'tr', 'ko', 'pt', 'ru', 'ja'];
// Land -> Sprache (nur wo es eindeutig genug ist; der Rest gilt als "unbekannte Sprache" -> Liste)
const REGION = {TR:'tr',DE:'de',AT:'de',GB:'en',US:'en',AU:'en',IE:'en',NZ:'en',PL:'pl',FR:'fr',ES:'es',MX:'es',AR:'es',CO:'es',CL:'es',PE:'es',VE:'es',
  KR:'ko',KP:'ko',BR:'pt',PT:'pt-PT',RU:'ru',JP:'ja',IT:'it',NL:'nl',SE:'sv',CZ:'cs',UA:'uk',RO:'ro',MD:'ro',HU:'hu',GR:'el',CY:'el',FI:'fi',DK:'da',NO:'no',
  TH:'th',VN:'vi',ID:'id',SA:'ar',EG:'ar',AE:'ar',MA:'ar',DZ:'ar',TN:'ar',IQ:'ar',SY:'ar',LB:'ar',CN:'zh-CN',TW:'zh-TW',HK:'yue',BG:'bg',RS:'sr',HR:'hr',BA:'bs',SK:'sk',
  SI:'sl',LT:'lt',LV:'lv',EE:'et',IL:'iw',IN:'hi',MY:'ms',PH:'tl',IR:'fa',AZ:'az',AL:'sq',MK:'mk',AM:'hy',KZ:'kk',UZ:'uz',MN:'mn',PK:'ur',BD:'bn',IS:'is',BY:'be',AF:'ps',
  GE:'ka',KH:'km',LA:'lo',MM:'my',NP:'ne',LK:'si'};
(async () => {
  let codes = null; const names = {};
  for (const l of APP) {
    const r = await fetch('https://translate.googleapis.com/translate_a/l?client=gtx&hl=' + l, {headers: {'User-Agent': 'Mozilla/5.0'}});
    const tl = (await r.json()).tl;
    codes = codes || Object.keys(tl);
    names[l] = codes.map(c => tl[c] || '');
  }
  const own = c => { try { const n = new Intl.DisplayNames([c], {type: 'language', fallback: 'none'}).of(c);
    return n && new Intl.DisplayNames([c], {type: 'language'}).resolvedOptions().locale.split('-')[0] === c.split('-')[0] ? n : ''; } catch (e) { return ''; } };
  const native = codes.map(own);
  const regions = {}, unknown = new Set(), az = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ';
  const dn = {}; for (const l of APP) dn[l] = {r: new Intl.DisplayNames([l], {type: 'region', fallback: 'none'}), l: new Intl.DisplayNames([l], {type: 'language', fallback: 'none'})};
  for (const [cc, code] of Object.entries(REGION)) (regions[code] = regions[code] || []).push(...new Set(APP.map(l => dn[l].r.of(cc))));
  for (const a of az) for (const b of az) if (!REGION[a + b]) for (const l of ['en', 'de']) { const n = dn[l].r.of(a + b); if (n) unknown.add(n); }
  const low = az.toLowerCase(), have = new Set(codes.map(c => c.split('-')[0]).concat(['he', 'jv', 'fil', 'nb', 'nn', 'zh']));
  for (const a of low) for (const b of low) for (const c of ['', ...low]) if (!have.has(a + b + c)) for (const l of ['en', 'de']) { const n = dn[l].l.of(a + b + c); if (n) unknown.add(n); }
  const enc = {codes, names, native, regions, unknown: [...unknown].sort()};
  fs.writeFileSync(path.join(__dirname, '..', 'chat_langs.json'), JSON.stringify(enc) + '\n');
  console.log(codes.length, 'Sprachen', unknown.size, 'unbekannte', fs.statSync(path.join(__dirname, '..', 'chat_langs.json')).size, 'Bytes');
})();
