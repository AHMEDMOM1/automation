‏# دليل النشر المجاني على `Azure for Students`

‏يشرح هذا الدليل خطوة بخطوة كيفية تشغيل البوت و`FreeLLMAPI` ومتصفح `Chromium` المخفي على خادم `Ubuntu Linux` مجاني `24/7` باستخدام منحة الطلاب `Azure for Students` (رصيد `\$100` مجاني لمدة سنة، **بدون بطاقة بنكية**).

## ‏١. تفعيل حساب `Azure for Students`

1. ‏افتح صفحة الطلاب الرسمية: `https://azure.microsoft.com/free/students/`
2. ‏سجّل بحساب مايكروسوفت وأكّد صفتك الجامعية عبر بريد جامعة الفرات (`@firat.edu.tr`) أو عبر `GitHub Student Developer Pack`.
3. ‏بعد التفعيل ستحصل على رصيد `\$100` مجاني بدون طلب أي بطاقة ائتمان.

## ‏٢. إنشاء خادم `Ubuntu VM` مجاني داخل بوابة `Azure`

1. ‏من بوابة `Azure Portal` ابحث عن **`Virtual machines`** واضغط **`Create` ← `Azure virtual machine`**.
2. ‏اختر الإعدادات التالية:
   - ‏**Image:** اختر `Ubuntu Server 24.04 LTS - x64 Gen2`.
   - ‏**Size:** اختر `Standard_B1s` (`1 vCPU`، `1 GB RAM` — مجاني حتى `750` ساعة شهرياً، والسكربت يضيف تلقائياً `2 GB Swap`) أو `Standard_B2s` (`2 vCPU`، `4 GB RAM` لسرعة أعلى لـ `Chromium` ضمن رصيد الـ `\$100`).
   - ‏**Authentication type:** اختر `SSH public key` واحفظ ملف المفتاح `.pem` عند التنزيل.
   - ‏**Inbound ports:** افتح المنفذ `SSH (22)` فقط (لا تفتح المنفذ `7860` للعامة للأمان).

## ‏٣. رفع المشروع وتشغيله بأمر واحد

1. ‏تأكد من وضع معرّفك الشخصي في `.env` المحلي أو على السيرفر داخل `TELEGRAM_ALLOWED_CHAT_IDS` (لأخذ معرّفك أرسل `/myid` للبوت).
2. ‏ارفع مجلد المشروع إلى الخادم عبر `scp` (تأكد قبل الرفع من عدم إيقاف عمل النسخة المحلية بعد تشغيل السيرفر):

```powershell
scp -i your-key.pem -r "D:\Prog\automation-main\automation-main\Group Summaries" azureuser@<VM_IP>:~/furat-bot
```

3. ‏اتصل بالخادم عبر `SSH` وشغّل سكربت التجهيز التلقائي:

```bash
ssh -i your-key.pem azureuser@<VM_IP>
cd ~/furat-bot
rm -rf .venv selenium-profile .tmp __pycache__
bash deploy/azure_setup.sh
```

> ‏**ملاحظة أمنية:** المنفذ `7860` مربوط بـ `127.0.0.1` فقط داخل الخادم، لذا فإن لوحة `FreeLLMAPI` محجوبة عن الإنترنت بالكامل ولا تصل إليها إلا عبر نفق `SSH`.

## ‏٤. تسجيل دخول واتساب وفتح لوحة `FreeLLMAPI` عن بُعد

1. ‏**ربط واتساب من هاتفك:** أرسل الأمر `/login_wa` إلى بوتك `@SummaryFirat_bot` على تلغرام؛ سيلتقط الخادم صورة رمز `QR` ويرسلها لك فوراً على تلغرام، امسحها من تطبيق واتساب (`الأجهزة المرتبطة`) وستُحفظ الجلسة بشكل دائم داخل مجلد `./data/selenium-profile` على القرص الصلب للخادم.
2. ‏**فتح لوحة `FreeLLMAPI` عند الحاجة:** من جهازك افتح نفق `SSH` ثم افتح `http://127.0.0.1:7860` في متصفحك لإضافة مفاتيح مزودين إضافية أو مراجعة الإحصائيات:

```powershell
ssh -i your-key.pem -L 7860:127.0.0.1:7860 azureuser@<VM_IP>
```

3. ‏**إيقاف أي نسخة محلية قديمة:** تأكد من عدم تشغيل [`bot.py`](../bot.py) على جهازك ويندوز أثناء عمل الحاوية على `Azure` حتى لا يحدث تعارض اتصال بتلغرام.
