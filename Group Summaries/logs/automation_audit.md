‏# سجل المراقبة والتحسين التلقائي المستمر — بوت ملخصات جامعة الفرات

‏هذا السجل يوثّق كل دورة تشغيل دورية لنظام الأتمتة (كل `3` أيام الساعة `09:00` صباحاً بتوقيت `Europe/Istanbul`)، ويشمل:
- ‏**حالة الخدمات المباشرة:** فحص خادم البوت على `Azure` (`neonize`)، وخادم `FreeLLMAPI` السحابي، وحالة `Telegram Webhook`، وسلامة قاعدة البيانات والملخصات على `/home/data/`.
- ‏**مصفوفة الاختبارات الشاملة:** نتائج جميع اختبارات الإدخال والنوافذ الزمنية والحدود وتنسيق `RTL` والـ `Webhook`.
- ‏**جودة المخرجات ومنطق الطلب:** مقارنة الملخصات المحفوظة مع الرسائل الفعلية في قاعدة البيانات والتحقق من عدم تسرب الضوضاء أو أرقام الهواتف.
- ‏**الأخطاء والإصلاحات والتحسينات المستمرة:** أي عطل تم إصلاحه، أو كلمات مفتاحية جامعية أُضيفت، أو إعادة نشر تم تنفيذها مع نتيجة التحقق بعدها.

---

## ‏دورة 2026-11-24 — التشغيل التجريبي الشامل والإصلاحات الأولية

- ‏**حالة الخدمات المباشرة بعد النشر (`6bca2000`):** البوت على `Azure` يعمل بنجاح (`HTTP 200` و`neonize_ready: true`)، وحماية الـ `Webhook` ترفض الطلبات غير المصرح بها (`HTTP 403`)، وخادم `FreeLLMAPI` متصل (`51` نموذجاً متاحاً من `316`)، والربط على تيليغرام سليم (`9` أوامر و`0` أخطاء)، وملفات جلسة الواتساب (`2.83 MB`) والرسائل (`2.05 MB`) سليمة.
- ‏**نتيجة الاختبارات الشاملة:** نجاح تجميع كل الملفات واجتياز `40/40` اختباراً (`0.645s`) تشمل جميع النوافذ الزمنية والحدود والأرقام العربية وتدقيق المنطق وحزمة النشر.
- ‏**تقييم المخرجات ومنطق الطلب واكتشاف الأخطاء:**
  - ‏تم رصد ملخص تاريخي سابق (`74d6ad33`) سرّب نص التفكير الإنجليزي من نموذج الذكاء الاصطناعي بدلاً من الملخص العربي.
  - ‏تم رصد خطأ في تنقيح أرقام الهواتف أدى لإخفاء التواريخ مثل `2026-11-23`.
  - ‏تم رصد عدم ظهور الفترة الزمنية المختارة في ترويسة الملخص وبقاء عبارة `آخر N رسالة` في نصوص الإعدادات، إضافةً لنقص كلمات جامعية متداولة (`فيزيك`، `لاب`، `كملك`، `مستوصف`، `اذن السفر`، `desenler`، `kimlik`، `fizik`، `debsis`، `girişimcilik`).
  - ‏أثناء أول تجربة نشر كشف الفحص أن حزمة النشر استخدمت `requirements.txt` المحلي بدل `requirements-azure.txt` مما تسبب بتوقف الحاوية (`No module named 'tornado'`).
- ‏**الإصلاحات والتحسينات المطبّقة والمنشورة:**
  - ‏منع تسرب كتل التفكير والرسائل الإنجليزية الإنشائية في [summarize_groups.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/execution/summarize_groups.py).
  - ‏تعديل منقّح الأرقام لحفظ التواريخ وتضمين الفترة الزمنية في الترويسة ومنع كسر محاذاة `RTL` بالأسطر المتعددة في [telegram_send_digest.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/execution/telegram_send_digest.py).
  - ‏تحديث نصوص الإعدادات، وإصلاح مسح الحد المؤقت بعد التخصيص، ومنع `0h` في [bot.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/bot.py)، وإضافة تفاصيل الفترة والطلب في [digest_pipeline.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/orchestration/digest_pipeline.py)، وإثراء الكلمات في [settings.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/config/settings.py).
  - ‏تعديل [bot_qa_audit.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/scripts/bot_qa_audit.py) لتضمين `requirements-azure.txt` كـ `requirements.txt` داخل حزمة النشر والتحقق المزدوج من صحة الحاوية وسجل بدء التشغيل `StartupLogs`.

## ‏تحديث تحسيني 2026-11-24 — إضافة تصنيف وترشيح نوع الرسائل (`10` فئات + `/types`)

- ‏**التحسين المنفّذ عبر الطبقات:** إضافة تصنيف ذكي لنوع الرسائل (`MESSAGE_TYPE_DEFS`) وترتيب الأولويات حسب الأهمية العاجلة والترشيح الدقيق في [settings.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/config/settings.py) و[user_prefs.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/execution/user_prefs.py) و[filter_university_messages.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/execution/filter_university_messages.py) و[summarize_groups.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/execution/summarize_groups.py) و[telegram_send_digest.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/execution/telegram_send_digest.py) و[digest_pipeline.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/orchestration/digest_pipeline.py) و[bot.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/bot.py).
- ‏**الفئات الـ 10 المدعومة:** الوضع الشامل (أهم الرسائل بالعدد المحدد)، أساتذة المواد، أسماء المواد، إلغاء أو تأجيل درس (`priority_bonus=20`)، العطل الرسمية (`priority_bonus=20`)، الامتحانات والأسئلة، الواجبات والمشاريع، الحضور والأكواد والقاعات، الملفات والسلايدات والروابط، وشؤون الطلبة والـ `OBS` والسكن؛ مع دعم اختيار عدة فئات معاً وحفظ التفضيلات والأمر الجديد `/types` وزر `🏷 النوع` في اللوحة.
- ‏**تطوير المراقبة التلقائية:** إضافة الأمر `types` لقائمة الفحص واكتشاف أسماء الأساتذة والمواد تلقائياً (`discovered_professors`, `discovered_courses`) في [bot_qa_audit.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/scripts/bot_qa_audit.py) وإضافة اختبارات `MessageTypesMatrixTests` في [test_exhaustive_matrix.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/tests/test_exhaustive_matrix.py).
- ‏**التحقق والنشر:** نجح تجميع كل الملفات واجتياز `44/44` اختباراً (`1.068s`)، واكتمل النشر السحابي (`e920c100-ddde-40e2-b0db-a39eeee3d056`، `status=4`) والفحص الشامل بعد النشر بنجاح كامل (`overall_ok: true` وتسجيل جميع الأوامر الـ `10`).

## ‏تحديث تحسيني عميق 2026-11-24 — البحث الدلالي والاستدلال السياقي على الأسئلة والأجوبة

- ‏**تشخيص المشكلة المبلّغ عنها:** في محادثات `24` نوفمبر (`Yazılım 2. Öğretim 3. Sınıf`)، ورد سؤال `"Mikro lab var mı"` تبعه بعد دقيقة رد قصير مستقل `"Yok"` بدون اقتباس `reply_to`، كما تكررت ردود `"."` المقتبسة لإعلانات سابقة.
- ‏**الحل المزدوج عبر كافة الفئات الـ 9:**
  - ‏حفظ حقل `quoted_text` في [whatsapp_neonize.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/execution/whatsapp_neonize.py) وإثراء كل فئة بـ `semantic_hint` وعبارات غير مباشرة في [settings.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/config/settings.py).
  - ‏إضافة محرك `_infer_conversational_context` و`_effective_msg_text` و`build_semantic_context_group` في [filter_university_messages.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/execution/filter_university_messages.py) لربط الأسئلة والأجوبة ضمن نافذة `5` دقائق واستنتاج الإلغاءات/العطل الضمنية ومنع تسرّب أسئلة الامتحانات إلى الإلغاءات.
  - ‏إضافة وضع البحث الدلالي والفرز السياقي (`semantic_filter=True`) في [summarize_groups.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/execution/summarize_groups.py) وربطه في [digest_pipeline.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/orchestration/digest_pipeline.py).
- ‏**التحقق والنشر:** اجتياز `47/47` اختباراً (`1.242s`) وإثبات التطابق على قاعدة البيانات الحية، والنشر على `Azure` (`a23e927b-52d8-4179-8438-1ae3802bb937`، `status=4`) والفحص الشامل (`overall_ok: true`).

## ‏إصلاح عاجل 2026-11-24 — زر الإلغاء وانتهاء صلاحية الأزرار وبداية تشغيل `Webhook`

- ‏**التشخيص المباشر:** تبين أن خادم `Azure` (`furat-digest-bot-ah26`) لم يتوقف نهائياً، بل دخل في وضع السكون المجاني (`Free F1`) ثم استغرق نحو `16` ثانية لإعادة الإقلاع عند `12:12 UTC` مما سبّب خطأ `502 Bad Gateway` مؤقت في `Telegram Webhook`، تزامناً مع `3` ثغرات برمجية في [bot.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/bot.py): تعطل `callback_handler` عند رمي `BadRequest: Query is too old` من `query.answer()`، وغياب زر إعادة فتح القائمة بعد الضغط على `❌ إلغاء`، ومنافسة بدء التشغيل في `_run_webhook` وغياب مسار `/robots933456.txt`.
- ‏**الإصلاحات المطبّقة:**
  - ‏إضافة زر `📋 فتح لوحة التلخيص` (`back_main`) عند الإلغاء، وحماية `query.answer()` من انتهاء المهلة، وإضافة بديل `reply_text` في `_safe_edit` عند تعذر تعديل رسالة قديمة في [bot.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/bot.py).
  - ‏إضافة اختصارات عربية لطلب القائمة أو الخدمة (`القائمة`، `تلخيص`، `طلب خدمة`، `ابدأ`) لفتح لوحة التلخيص مباشرة حتى مع مسح أي حالة انتظار عالقة في `_text_router_handler`.
  - ‏إضافة مسار `/robots933456.txt` وإشارة الجاهزية `ready_event` في `_TelegramWebhookHandler` وتشغيل `_post_startup_sync` بالخلفية في [bot.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/bot.py)، مع إضافة اختبارات الانحدار في [test_exhaustive_matrix.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/tests/test_exhaustive_matrix.py).
- ‏**التحقق والنشر:** اجتياز `49/49` اختباراً (`0.830s`) واكتمال النشر على `Azure` (`e9c220df-b2dc-4f62-952a-7db9a9418d41`، `status=4`) والفحص الشامل `--audit` بنجاح (`overall_ok: true`، `pending_update_count: 0`، `last_error_message: ""`).

## ‏دورة 2026-11-26 — تشغيل تجريبي للأوتوميشن والتحقق من الصلاحيات

- ‏**حالة الخدمات المباشرة:** خادم البوت على `Azure` يعمل (`health_status_code: 200`، `neonize_ready: true`، رفض غير المصرح به `403`، `startup_check.latest_status: "success"`)، وخادم `FreeLLMAPI` متصل (`51` نموذجاً متاحاً من `321`)، والربط على تيليغرام سليم (`10` أوامر مسجّلة، `pending_update_count: 0`، `last_error_message: ""`).
- ‏**نتيجة الاختبارات والتدقيق:** نجح جميع الـ `49` اختباراً (`0.934s` مباشرة و`0.969s` ضمن `--audit`)، وجاءت نتيجة الفحص الشامل `overall_ok: true` مع `log_errors: []` و`historical_digest_warnings: []` وسلامة جميع الملخصات الحية الثلاثة المفحوصة (`0` تسريب هواتف أو مخالفات `RTL`).
- ‏**التحقق من الصلاحيات:** مطابقة جميع الأوامر المطلوبة (`scripts/bot_qa_audit.py`، `-m unittest`، `-m py_compile`) وصلاحية مجلد العمل في إعدادات أوتوميشن `Furat Bot Auto-QA & Continuous Improver`.

## ‏إصلاح عاجل 2026-11-28 — توقف التلخيص (`exit code: 131`) وتوقف سحب رسائل واتساب الأخيرة

- ‏**تشخيص المشكلة المزدوجة:**
  - ‏توقّف عملية الحاوية أثناء سحب واتساب بتاريخ `2026-11-27 07:43 UTC` برمز خروج `131` (`SIGQUIT` من بيئة `Go/neonize` أثناء استهلاك `Telegram Webhook`)، مما أدى لبقاء المستخدم على رسالة `⏳ جاري قراءة كامل رسائل الفترة...` دون استكمال أو إشعار.
  - ‏تجمّد أرشيف `wa_messages.db` عند `2026-11-25 14:55 (+03:00)` لأن دالة `on_connected` كانت تستدعي `_refresh_groups` (`14` عملية `commit` منفردة في وضع `DELETE`) داخل رد نداء `CGO` فتستغرق معظم مهلة المزامنة `NEONIZE_SYNC_WAIT=12` قبل وصول الرسائل المؤجلة (`OfflineSync`)؛ إضافة لضياع الملفات بلا وصف نصي والاستطلاعات والرسائل المعدّلة واحتمال إسقاط الفلتر الدلالي لنتائج المرحلة الأولى.
- ‏**الإصلاحات المطبّقة:**
  - ‏عزل مزامنة واتساب في عملية فرعية مستقلة `_sync_session_isolated` (مع إنهاء فوري `os._exit(0)` بعد طباعة النتيجة حتى لا تسقط الحاوية بسبب منظّف الذاكرة في `Go`)، ونقل `_refresh_groups` لما بعد انتهاء المزامنة مع مهلة صبورة تنتظر `OfflineSyncCompletedEv` وتفعل وضع `WAL` المحلي المؤقت وتصفره إلى `DELETE` في [whatsapp_neonize.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/execution/whatsapp_neonize.py).
  - ‏دعم استخراج أسماء الملفات المرفقة (`fileName`) بدون نص، والاستطلاعات (`pollCreationMessage`/`pollCreationMessageV3`)، والرسائل المعدّلة (`editedMessage`)، وإضافة `get_latest_archived_timestamp`.
  - ‏إضافة شبكة أمان في [digest_pipeline.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/orchestration/digest_pipeline.py) للرجوع إلى نتائج المرحلة الأولى عند سقوط الفلتر الدلالي مع ذكر تاريخ آخر رسالة مؤرشفة عند فراغ الفترة، وحماية تنفيذ التلخيص بمهلة `240` ثانية مع زر إعادة فتح اللوحة في [bot.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/bot.py).
- ‏**التحقق والنشر:** إضافة `5` اختبارات انحدار في [test_exhaustive_matrix.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/tests/test_exhaustive_matrix.py) واجتياز `54/54` اختباراً (`1.081s`)، وتفعيل سجلات الحاوية على `Azure`، واكتمال النشر (`53f2a304-9e84-4385-8862-3b2573e33d6e`، `status=4`) والفحص الشامل (`overall_ok: true`، `available_models: 52/315`، `log_errors: []`).

## ‏إصلاح عاجل 2026-11-28 (الدفعة 2) — منع تكرار القوالب الوهمية من `FreeLLMAPI`

- ‏**تشخيص الحادثة (`9a36956c`):** بعد نجاح سحب `112` رسالة جديدة لأيام `25`–`27` نوفمبر (`76` رسالة ضمن نافذة `7` أيام لمجموعة `Yazılım 2. Öğretim 3. Sınıf` شملت `12` رسالة إلغاء/تأجيل و`6` ملفات)، أعاد أحد النماذج الضعيفة في `FreeLLMAPI` (`auto`) نص مثال القالب حرفياً (`"نقطة بالعربية 1"`, `"عنوان بالعربية"`, `"تاريخ اختياري أو null"`, `"مطلوب بالعربية 1"`).
- ‏**الإصلاحات المطبّقة:**
  - ‏إزالة عبارات الأمثلة القابلة للنسخ من قالب المرحلة الأولى والمرحلة الثانية واستبدالها بوصف واضح للمفاتيح، مع رفع المحاولات إلى `MAX_RETRIES = 4`، وتوسيع `_PROMPT_LEAK_MARKERS`، وإضافة `_result_looks_invalid` و`_sanitize_llm_result` في [summarize_groups.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/execution/summarize_groups.py) لرفض القوالب الوهمية وتنقية التواريخ الفارغة تلقائياً.
  - ‏إضافة اختبار `test_arabic_template_placeholder_echo_rejected_and_retried` في [test_exhaustive_matrix.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/tests/test_exhaustive_matrix.py)، وتحديث [bot_qa_audit.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/scripts/bot_qa_audit.py) لتصنيف أي ملخص يسبق وقت نجاح أحدث نشر ضمن `historical_digest_warnings`.
- ‏**التحقق والنشر:** اجتياز `55/55` اختباراً (`1.173s`)، والنشر على `Azure` (`46ddd29f-1723-4f93-8f5f-04152957b3c2`، `status=4`)، ونجاح `--audit --json` بالكامل (`overall_ok: true`، `available_models: 52/315`، `log_errors: []`).

## ‏إصلاح عاجل 2026-11-28 (الدفعة 3) — سلسلة تبديل النماذج وضغط السياق والتحقق الحي من المخرجات

- ‏**تشخيص الفشل (`a124cfc8`):** فشل طلب `48` ساعة عند إرسال وضع `auto` جميع المحاولات الأربع لنفس النموذج (`nvidia/nemotron-3.5-lightning:free`) الذي أعاد نص تفكير إنجليزي، بينما وصلت نماذج `OVH` لحالة `HTTP 429` وبقي تضخّم سياق المرحلة الثانية (`92` رسالة / `10,298` حرفاً) يستهلك ميزانية التفكير في النماذج البديلة.
- ‏**الإصلاحات المطبّقة:**
  - ‏تقليص حشو السياق في `build_semantic_context_group` ضمن [filter_university_messages.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/execution/filter_university_messages.py) للتركيز على مطابقات المرحلة الأولى وجيرانها `±1` (`25`–`40` رسالة كحد أقصى بدلاً من `92`).
  - ‏تحديث سلسلة التبديل التلقائي `DEFAULT_MODEL_FALLBACK_CHAIN` في [summarize_groups.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/execution/summarize_groups.py) لتشمل بدائل `OpenRouter` الحية (`kilo-auto`, `nemotron-3.5-super-vl`, `free-router`, `nemotron-3-ultra-550b`) بجانب نماذج `OVH` و`auto`، وضغط الطوابع والأمثال في `_format_msg_line` و`_build_prompt` مع إزالة التكرار عبر `_dedupe_text_items`، وإضافة اختبار `test_model_fallback_chain_rotates_past_429_and_reasoning_leaks` في [test_exhaustive_matrix.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/tests/test_exhaustive_matrix.py).
- ‏**التحقق الحي والنشر:** اجتياز `56/56` اختباراً (`1.193s`)، ونجاح التشغيل الحي المباشر على رسائل `Yazılım 2. Öğretim 3. Sınıf` الفعلية لكلا السيناريوهين:
  - ‏سيناريو `48h` (`cancellations` + `files_slides`): نجاح عبر `openrouter/free` (`3` نقاط + إعلانين + مهمتين، `non_rtl=[]`, `phone_leaks=0`).
  - ‏سيناريو `168h` (`all_important`): نجاح عبر `nvidia/nemotron-3-ultra-550b-a55b:free` (`10` نقاط + `10` إعلانات + `10` مهام، `non_rtl=[]`, `phone_leaks=0`).
  - ‏النشر السحابي (`c90fa797-e2ee-4d34-adb1-f8185cbf7ade`، `status=4`) والفحص الشامل `--audit` (`overall_ok: true`، `tests_ran: 56`، `log_errors: []`).

## ‏إصلاح عاجل 2026-11-28 (الدفعة 4) — تشخيص نماذج الذكاء الاصطناعي والملخص الاستخراجي ومنظومة الاختبار الشامل

- ‏**تشخيص حوادث `Yazılım(İÖ) 4. Sınıf` (`682fe90c`, `3b055465`, `25d8402b`):**
  - ‏وصلت نماذج `OVH AI Endpoints` الستة (`qwen2.5-vl-72b`, `mistral-small-3.2-24b`, إلخ) لحصة الحد اليومي `HTTP 429` (~`18–21` ساعة إعادة ضبط)، فبقيت نماذج التفكير المجانية على `OpenRouter` (`free-router`, `nemotron-3.5-super-vl`, `kilo-auto`).
  - ‏أثبت القياس المخبري المباشر أن هذه النماذج تستهلك `3,500–7,300` توكن تفكير قبل كتابة `JSON` العربي وتستغرق `44–53` ثانية على طلب بـ `4` فئات (`23` رسالة)، مما جعل سقف `max_tokens=4500` السابق يبتر الرد في المنتصف (`reasoning leak`) ومهلة `45` ثانية تسقط الرد قبل نهايته بـ `0.7–8` ثوانٍ.
- ‏**الإصلاحات المطبّقة:**
  - ‏إعادة ترتيب سلسلة النماذج في [summarize_groups.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/execution/summarize_groups.py) مع تخزين مؤقت لانتهاء حصة `429`/`502` (`_record_model_cooldown`) لتخطي المسارات المعطّلة فوراً، ورفع `max_tokens` إلى `8000` ومهلة الطلب إلى `75` ثانية (`175s` للمجموعة)، وتقصير البرومبت متعدد الفئات وتكرار المحاولة بالوضع المضغوط (`compact=True`) عند الفشل، وتطوير استخراج `JSON` المضمّن (`raw_decode`) وتطبيع مفاتيح `summary`/`tasks`.
  - ‏إضافة الملخص الاستخراجي العربي النظيف `build_extractive_fallback_digest` في [summarize_groups.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/execution/summarize_groups.py) وربطه في [digest_pipeline.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/orchestration/digest_pipeline.py) لضمان عدم وصول أي رسالة خطأ `⚠️` للمستخدم حتى لو تعطل كل المزوّدين، مع منع تقدم مؤشر `since_last` عند استخدام الاحتياط؛ ورفع مهلة [bot.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/bot.py) إلى `300` ثانية.
  - ‏بناء أداة الاختبار الضغطي الشاملة [bot_stress_test.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/scripts/bot_stress_test.py) لقياس كافة الفئات الـ `10` والنوافذ الزمنية والحدود وحالات الفشل الإجبارية (`--offline`) والاختبار الحي المباشر (`--live`) دون إرسال أي رسائل تجريبية إلى مجموعات الجامعة الحقيقية.
- ‏**التحقق والنشر:**
  - ‏اجتياز `60/60` اختبار وحدة (`1.500s`) و`67/67` حالة في مصفوفة الضغط المحلية `--offline`.
  - ‏اجتياز `6/6` سيناريوهات حية `--live` ضد خادم `furat-llm-ah26`، بينها طلب `Yazılım(İÖ) 4. Sınıf` الفعلي بـ `23` رسالة و`4` فئات عبر `nvidia/nemotron-3.5-super-vl:free` (`10` نقاط عربية نظيفة، `0` تسريبات تفكير/أرقام، `100%` `RTL`).
  - ‏النشر على `Azure` (`12451334-983c-48c9-9f50-a784ec2d9251`، `status=4`) والفحص الشامل `--audit` (`overall_ok: true`، `log_errors: []`).

## ‏تحسين تحسيني 2026-11-28 (الدفعة 5) — رفع جودة الصياغة العربية وتنسيق البطاقات وإصلاح ترتيب التواريخ (`BiDi`)

- ‏**ملاحظات التحسين على المخرجات الحية (`c7bfd1e0`):** رصد ركاكة في بعض العبارات (مثل `"اقتراح سياقي"` و`"طُرح سؤال"` بدون نتيجة واضحة)، وبقاء مصطلحات تركية/إنجليزية مثل `Lab dersi` و`Kalite dersi` و`İş yeri eğitim belgesi` و`föy ve datasets` وسط النص العربي، والتصاق `🗓 11-27` بالعنوان بسبب تداخل `BiDi`، وتكرار نفس الخبر في `3` أقسام بدون فواصل مريحة.
- ‏**التحسينات المطبّقة:**
  - ‏تحديث قواعد الصياغة في [summarize_groups.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/execution/summarize_groups.py) لإلزام النماذج بترجمة المصطلحات الأكاديمية للعربية السلسة، وذكر النتيجة النهائية والجواب مباشرةً، والفصل بين أرقام الأسابيع (`11، 12، 13`) والتواريخ، وكتابة كل نقطة بصيغة `«عنوان قصير: ملخص واضح»` دون تكرار مع الإعلانات، وإضافة `_strip_md_wrappers` ومنع تكرار الإعلانات في `_sanitize_llm_result`.
  - ‏إعادة تصميم مظهر التلخيص في [telegram_send_digest.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/execution/telegram_send_digest.py) بإضافة `_clean_md_text` و`_format_bullet_lines` لوضع كل موضوع في عنوان عريض مع سطر شرح منفصل ومسافة فراغية، ووضع موعد كل إعلان `🗓 الموعد: ...` في سطر `RTL` مستقل، وحفظ سلامة `Markdown v1`.
- ‏**التحقق والنشر:** إضافة اختبار `test_digest_layout_spacing_bidi_date_line_and_bold_topics` في [test_exhaustive_matrix.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/tests/test_exhaustive_matrix.py)، واجتياز `61/61` اختبار وحدة (`2.182s`) و`67/67` مصفوفة الضغط `--offline`، ونجاح المعاينة الحية لمجموعة `Yazılım(İÖ) 4. Sınıf`، واكتمال النشر على `Azure` (`a8619021-0361-431f-8425-410e4616dc7e`، `status=4`) و`--audit --json` (`overall_ok: true`، `log_errors: []`).

## ‏إصلاح تجربة الفراغ و`BiDi` 2026-11-28 — توقيت آخر نشاط لكل مجموعة وأزرار توسيع الفترة (`run_tw:`)

- ‏**تشخيص شكاوى `16:35` (`b9b91771`, `afd18e28`):** كانت المجموعتان المختارتان (`Yazılım 2. Öğretim 3. Sınıf` و`Yazılım(İÖ) 4. Sınıf`) فعلاً بلا رسائل جديدة ضمن آخر `6` ساعات (آخر رسالة فيها كانتا `2026-11-28 02:05` و`2026-11-27 21:46`)، بينما سبب الحيرة كان إظهار `get_latest_archived_timestamp()` للوقت العام لآخر رسالة من مجموعة أخرى غير مختارة (`FÜ 2B` الساعة `16:34`)، إضافة لعكس اتجاه `16:34 28-11-2026` والنقطة `•` بجوار الاسم التركي في تيليغرام وعدم وجود أزرار سريعة لتوسيع الفترة.
- ‏**الإصلاحات المطبّقة:**
  - ‏إضافة `get_latest_archived_timestamps_by_group` في [whatsapp_neonize.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/execution/whatsapp_neonize.py) لحصر آخر نشاط على المجموعات المختارة فقط.
  - ‏دعم `reply_markup` في `_send_message` ضمن [telegram_send_digest.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/execution/telegram_send_digest.py).
  - ‏إضافة `_format_ts_rtl` (`بتاريخ YYYY-MM-DD الساعة HH:MM`) و`_build_empty_window_keyboard` و`_send_empty_window_notice` في [digest_pipeline.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/orchestration/digest_pipeline.py) لعرض آخر نشاط لكل مجموعة مختارة بدقة مع أزرار فورية (`آخر 24 ساعة`، `آخر 48 ساعة`، `آخر 7 أيام`، `فتح لوحة التلخيص`).
  - ‏إضافة معالج `run_tw:` السريع وتعديل بادئة عرض المجموعات إلى `📌 المجموعة: ...` في [bot.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/bot.py).
- ‏**التحقق والنشر:** إضافة `3` اختبارات انحدار في [test_exhaustive_matrix.py](file:///d:/Prog/automation-main/automation-main/Group%20Summaries/tests/test_exhaustive_matrix.py)، واجتياز `py_compile` و`64/64` اختبار وحدة (`1.413s`) و`67/67` حالة `--offline`، واكتمال النشر على `Azure` (`b9ca2b84-fcd1-41d2-84bc-a2db0233144d`، `status=4`) والفحص الشامل `--audit --json` (`overall_ok: true`، `log_errors: []`).
