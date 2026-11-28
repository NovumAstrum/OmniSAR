// Urdu labels for the viewer's chrome. util.h() passes every text child and every title,
// aria-label, placeholder and alt through t(), so a label written in English anywhere in the
// viewer shows in Urdu when it is in this table. Data (place names, IDs, notes, report text)
// is never in it and stays as it is. Numbers and dates stay in Latin digits.
// The wording is a first draft: a native speaker should check it before anyone relies on it.

export const LANGS = { en: 'English', ur: 'اردو' };
export let lang = 'en';
try { lang = localStorage.getItem('omnisar.lang') === 'ur' ? 'ur' : 'en'; } catch { /* storage may be blocked */ }

export function setLang(l) {
  try { localStorage.setItem('omnisar.lang', l); } catch { /* ignore */ }
  location.reload();             // every screen is built from strings: a reload redraws them all
}

const UR = {
  // rail, top bar, notice
  'Map': 'نقشہ', 'Tickets': 'ٹکٹس', 'Ticket': 'ٹکٹ', 'Watchlist': 'واچ لسٹ', 'Reports': 'رپورٹس',
  'Feedback': 'فیڈبیک', 'Zones': 'زونز', 'Zone': 'زون', 'Method': 'طریقۂ کار',
  'Admin': 'ایڈمن', 'Forest office': 'محکمہ جنگلات کا دفتر', 'Forest area': 'جنگلاتی علاقہ', 'Forest areas': 'جنگلاتی علاقے',
  'CDA building control': 'سی ڈی اے بلڈنگ کنٹرول', 'Police station': 'تھانہ',
  'Police area': 'تھانے کا علاقہ', 'Police areas': 'تھانوں کے علاقے',
  'Demo role': 'ڈیمو کردار', 'Office': 'دفتر', 'Offices': 'دفاتر',
  'Zones are illustrative, built from OpenStreetMap; not official boundaries.':
    'زونز صرف وضاحتی ہیں، اوپن اسٹریٹ میپ سے بنائے گئے ہیں؛ یہ سرکاری حدود نہیں۔',
  'Hide': 'چھپائیں', 'How current the data is': 'ڈیٹا کتنا تازہ ہے', 'Latest data': 'تازہ ترین ڈیٹا',
  'Dark theme': 'گہرا تھیم', 'Light theme': 'ہلکا تھیم', 'Language': 'زبان',
  'OmniSAR, back to the map': 'OmniSAR، نقشے پر واپس',
  // sidebar
  'Alert, ticket, name, place or lat, lon': 'الرٹ، ٹکٹ، نام، جگہ یا عرض بلد، طول بلد', 'Search': 'تلاش',
  'Nothing found': 'کچھ نہیں ملا',
  'Alerts': 'الرٹس', 'Alert': 'الرٹ', 'Filters': 'فلٹرز', 'Context': 'پس منظر', 'Imagery': 'تصاویر',
  'Forest loss': 'جنگلات کا نقصان', 'Construction': 'تعمیرات',
  'Forest loss, high': 'جنگلات کا نقصان، اعلیٰ', 'Forest loss, medium': 'جنگلات کا نقصان، درمیانہ',
  'Construction, high': 'تعمیرات، اعلیٰ', 'Construction, medium': 'تعمیرات، درمیانہ',
  'High': 'اعلیٰ', 'Medium': 'درمیانہ', 'high': 'اعلیٰ', 'medium': 'درمیانہ',
  'Cause': 'وجہ', 'Pattern': 'نوعیت', 'Status': 'حیثیت', 'All': 'سب', 'Fire': 'آگ', 'No fire': 'آگ نہیں',
  'Transient': 'عارضی', 'Persistent': 'مستقل',
  'fire': 'آگ', 'no fire detected': 'آگ کا پتہ نہیں چلا', 'transient': 'عارضی', 'persistent': 'مستقل',
  'Closed': 'بند', 'Suppressed': 'روکا گیا', 'Not routed': 'کسی دفتر کو نہیں بھیجا گیا',
  'watchlist': 'واچ لسٹ', 'closed': 'بند', 'suppressed': 'روکا گیا', 'not routed': 'کسی دفتر کو نہیں بھیجا گیا',
  'open ticket': 'کھلا ٹکٹ', 'ticket': 'ٹکٹ', 'Ticket open': 'ٹکٹ کھلا ہے',
  'Fire hotspots': 'آگ کے مقامات', 'Fire hotspot': 'آگ کا مقام', 'None': 'کوئی نہیں',
  'Margalla park': 'مارگلہ پارک', 'ICT boundary': 'آئی سی ٹی کی حد', 'All ICT': 'پورا آئی سی ٹی',
  'Building footprints': 'عمارتوں کے خاکے', 'Building footprint': 'عمارت کا خاکہ',
  'Your sites': 'آپ کی جگہیں', 'Your site': 'آپ کی جگہ', 'Your area': 'آپ کا علاقہ',
  'Hansen forest loss': 'ہینسن: جنگلات کا نقصان',
  'Sensor': 'سینسر', 'Off': 'بند', 'Radar': 'ریڈار', 'Optical': 'آپٹیکل', 'Band': 'بینڈ', 'Area': 'رقبہ',
  'False colour': 'فالس کلر', 'Opacity': 'شفافیت', 'Previous scene': 'پچھلا منظر', 'Next scene': 'اگلا منظر',
  'Compare two dates': 'دو تاریخوں کا موازنہ',
  'Light': 'ہلکا', 'Streets': 'سڑکیں', 'Satellite': 'سیٹلائٹ',
  'Legend': 'علامات', 'Layers and filters': 'تہیں اور فلٹرز', 'Full map (Esc to leave)': 'پورا نقشہ (Esc سے واپس)',
  'Exit full map': 'پورے نقشے سے باہر', 'Download alerts in view': 'نظر آنے والے الرٹس ڈاؤن لوڈ کریں',
  'Alerts in view': 'نظر آنے والے الرٹس', 'CSV (table)': 'CSV (جدول)', 'KML (Google Earth)': 'KML (گوگل ارتھ)',
  'No layer is on': 'کوئی تہہ آن نہیں', 'Routed to an office': 'دفتر کو بھیجا گیا', 'Play': 'چلائیں',
  'Play through time': 'وقت کے ساتھ چلائیں',
  // loading
  'Starting': 'شروع ہو رہا ہے', 'Loading alerts': 'الرٹس لوڈ ہو رہے ہیں',
  'Loading construction alerts across ICT': 'پورے آئی سی ٹی کے تعمیراتی الرٹس لوڈ ہو رہے ہیں',
  'Loading fire hotspots': 'آگ کے مقامات لوڈ ہو رہے ہیں', 'Loading zones': 'زونز لوڈ ہو رہے ہیں',
  'Loading outlines': 'خاکے لوڈ ہو رہے ہیں', 'Loading the admin view': 'ایڈمن منظر لوڈ ہو رہا ہے',
  "Loading this office's area": 'اس دفتر کا علاقہ لوڈ ہو رہا ہے', 'Updating alerts': 'الرٹس تازہ ہو رہے ہیں',
  'Loading Hansen forest loss': 'ہینسن ڈیٹا لوڈ ہو رہا ہے',
  // alert panel
  'Detected': 'دریافت', 'Location': 'مقام', 'Winters': 'سردیاں', 'Evidence': 'ثبوت', 'Routing': 'ترسیل',
  'Notes': 'نوٹس', 'Note': 'نوٹ', 'Place': 'جگہ', 'Close (Esc)': 'بند کریں (Esc)', 'Close': 'بند کریں',
  'Copy link': 'لنک کاپی کریں', 'Copy coordinates': 'کوآرڈینیٹس کاپی کریں',
  'Previous alert': 'پچھلا الرٹ', 'Next alert': 'اگلا الرٹ',
  'Directions (Google Maps)': 'راستہ (گوگل میپس)', 'Open in Google Earth (KML)': 'گوگل ارتھ میں کھولیں (KML)',
  'Rename': 'نام بدلیں', 'Name': 'نام', 'Save': 'محفوظ کریں', 'Cancel': 'منسوخ', 'Remove': 'ہٹائیں',
  'Add a note': 'نوٹ لکھیں', 'Add': 'شامل کریں', 'Promote to ticket': 'ٹکٹ بنائیں', 'Take back': 'واپس لیں',
  'Show on map': 'نقشے پر دکھائیں', 'Show on the map': 'نقشے پر دکھائیں', 'Save as a site': 'جگہ کے طور پر محفوظ کریں',
  'Before': 'پہلے', 'After': 'بعد میں', 'Baseline': 'معمول', 'Change': 'تبدیلی', 'Show as a table': 'جدول کی شکل میں',
  'Hide the table': 'جدول چھپائیں', 'Sentinel-2': 'سینٹینل-2',
  // tickets
  'Due': 'آخری تاریخ', 'Due date': 'آخری تاریخ', 'History': 'تاریخچہ', 'Tier': 'درجہ', 'Overdue': 'تاخیر شدہ',
  'Type': 'قسم', 'Sort': 'ترتیب', 'Opened': 'کھلنے کی تاریخ', 'Hectares': 'ہیکٹر', 'No tickets': 'کوئی ٹکٹ نہیں',
  'Waiting for the admin': 'ایڈمن کا انتظار ہے', 'Open': 'کھلے',
  'Download these tickets (CSV)': 'یہ ٹکٹس ڈاؤن لوڈ کریں (CSV)',
  'Site photos': 'موقع کی تصاویر', 'Add photo': 'تصویر شامل کریں', 'No photos': 'کوئی تصویر نہیں',
  'Remove photo': 'تصویر ہٹائیں', 'Open full size': 'پوری تصویر کھولیں', 'Needs a note': 'نوٹ لازمی ہے',
  'Pending approval': 'منظوری زیر التوا', 'New': 'نیا', 'Acknowledged': 'وصول شدہ',
  'Inspected: confirmed': 'معائنہ: تصدیق ہو گئی', 'Inspected: false alarm': 'معائنہ: غلط الارم',
  'Not actionable': 'قابلِ کارروائی نہیں', 'Resolved': 'حل شدہ', 'Approve and send': 'منظور کر کے بھیجیں',
  'Acknowledge': 'وصول کریں', 'Resolve': 'حل کریں', 'Record': 'درج کریں',
  'Nothing on the watchlist': 'واچ لسٹ خالی ہے',
  // zones, settings
  'Draw a zone': 'زون بنائیں', 'Upload boundaries': 'حدود اپ لوڈ کریں', 'Settings': 'ترتیبات',
  'High tier': 'اعلیٰ درجہ', 'Medium tier': 'درمیانہ درجہ', 'Approval gate': 'منظوری کا مرحلہ',
  'Acknowledge in': 'وصولی کی مدت', 'Note required': 'نوٹ لازمی', 'Edit name and office': 'نام اور دفتر میں ترمیم',
  'Remove zone': 'زون ہٹائیں', 'Uploaded': 'اپ لوڈ شدہ', 'Drawn': 'بنایا گیا', 'Use them again': 'دوبارہ استعمال کریں',
  'New zone': 'نیا زون', 'Save zone': 'زون محفوظ کریں', 'Upload': 'اپ لوڈ', 'Restore': 'بحال کریں', 'File': 'فائل',
  'for outcomes': 'نتائج کے لیے', 'only when the admin promotes them': 'صرف جب ایڈمن ٹکٹ بنائے', 'by tier': 'درجے کے مطابق', 'on': 'آن', 'off': 'آف', 'no': 'نہیں',
  // reports, feedback, method
  'Generate report': 'رپورٹ بنائیں', 'LLM text': 'LLM متن', 'Download': 'ڈاؤن لوڈ',
  'No reports yet': 'ابھی کوئی رپورٹ نہیں', 'Template': 'سانچہ', 'LLM, checked': 'LLM، جانچ شدہ',
  'Moves and notes': 'اقدامات اور نوٹس', 'When': 'کب', 'Move': 'اقدام', 'No moves yet': 'ابھی کوئی اقدام نہیں',
  'Confirmed': 'تصدیق شدہ', 'False alarm': 'غلط الارم', 'Days to acknowledge': 'وصولی میں دن',
  'Method and limits': 'طریقۂ کار اور حدود', 'How it works': 'یہ کیسے کام کرتا ہے', 'Limits': 'حدود',
  'Data sources and licences': 'ڈیٹا کے ذرائع اور لائسنس',
  'OmniSAR could not start': 'OmniSAR شروع نہیں ہو سکا',
  'No alerts routed to this office': 'اس دفتر کو کوئی الرٹ نہیں بھیجا گیا',
};

/** The Urdu for an English UI string, or the string itself. */
export function t(s) {
  if (lang !== 'ur' || typeof s !== 'string') return s;
  return Object.prototype.hasOwnProperty.call(UR, s) ? UR[s] : s;
}

/** Translate the static page shell (index.html): text nodes and the labelling attributes. */
export function translateTree(root = document.body) {
  if (lang !== 'ur') return;
  const walk = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  for (let n = walk.nextNode(); n; n = walk.nextNode()) {
    const s = n.nodeValue.trim();
    if (s && UR[s]) n.nodeValue = n.nodeValue.replace(s, UR[s]);
  }
  for (const el of root.querySelectorAll('[title], [aria-label], [placeholder]')) {
    for (const a of ['title', 'aria-label', 'placeholder']) if (el.hasAttribute(a)) el.setAttribute(a, t(el.getAttribute(a)));
  }
}
export const TRANSLATED_ATTRS = new Set(['title', 'aria-label', 'placeholder', 'alt']);
