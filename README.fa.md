<div dir="rtl" lang="fa">

# بریج تلگرام و Muse

یک بریج صف فایل‌محور بین بات تلگرام و ایجنت شخصی (Muse یا هر رانتایمی که بتواند با یک هوک، ورکر بیدار کند). یک دیمن کوچک پایتونی تلگرام را poll می‌کند و هر پیام پذیرفته‌شده را به‌صورت فایل JSON در پوشه صف می‌گذارد؛ هوک هر ۵ ثانیه آن پوشه را چک می‌کند و **فقط** وقتی کاری هست، یک ورکر ایجنت را بیدار می‌کند. پس در حالت بیکار هیچ توکن ایجنتی مصرف نمی‌شود: دیمن هیچ API هوش مصنوعی‌ای صدا نمی‌زند و خروجی `{"wake": false}` هیچ‌کس را بیدار نمی‌کند.

مستندات انگلیسی: [README.md](README.md) ·
نصب: [INSTALL.md](INSTALL.md) ·
معماری: [ARCHITECTURE.md](ARCHITECTURE.md) ·
امنیت: [SECURITY.md](SECURITY.md) ·
تغییرات: [CHANGELOG.md](CHANGELOG.md) ·
ممیزی: [AUDIT_REPORT.md](AUDIT_REPORT.md) ·
باگ‌ها: [BUG_LEDGER.md](BUG_LEDGER.md) ·
بازیابی: [RECOVERY_GUIDE.md](RECOVERY_GUIDE.md) ·
تست‌ها: [TEST_REPORT.md](TEST_REPORT.md) ·
Muse Secure VM: ‏[MUSE_SETUP.md](MUSE_SETUP.md) ·
[MUSE_SECURITY.md](MUSE_SECURITY.md) ·
[MUSE_TROUBLESHOOTING.md](MUSE_TROUBLESHOOTING.md) ·
[MUSE_RECOVERY.md](MUSE_RECOVERY.md) ·
[MUSE_RUNTIME_COMPATIBILITY.md](MUSE_RUNTIME_COMPATIBILITY.md) ·
[MUSE_TEST_MATRIX.md](MUSE_TEST_MATRIX.md) ·
[MUSE_LIMITATIONS.md](MUSE_LIMITATIONS.md) · [PRODUCTION_HARDENING_REPORT.md](PRODUCTION_HARDENING_REPORT.md) · [RELEASE_CHECKLIST.md](RELEASE_CHECKLIST.md) · [RELEASE_NOTES.md](RELEASE_NOTES.md)

> **وضعیت — شاخه سخت‌سازی تولید (پیش‌انتشار، نه پایدار)**
>
> - **شاخه فعلی:** `feat/production-hardening-1.2.0` با commit `3bc2eb2d3ac2755787fb0b8251df0aeed3462e6e`؛ بر پایه Muse runtime و Fast Path اختیاری.
> - **CI شماره [۷۰](https://github.com/utra1377Atomic/telegram-muse-bridge/actions/runs/51819544830) با موفقیت ۹ از ۹ Job را گذراند**: Ubuntu، Windows و macOS با Pythonهای 3.11، 3.12 و 3.13. در هر Job تعداد ۳۸۳ تست اجرا شد؛ skipهای مختص پلتفرم در `TEST_REPORT.md` ثبت شده‌اند.
> - سخت‌سازی‌های جدید: backpressure اتمیک صف (پیش‌فرض ۱۰۰۰)، TTL هفت‌روزه‌ی درخواست‌های بدون claim با قفل مشترک claim و محافظت از دانلود مدیای فعال، سقف تجمیعی ۵۱۲ MiB برای cache مدیا، پاک‌سازی فایل موقت یتیم، بازیابی آلبوم هنگام پر بودن صف، اصلاح retry/liveness تایپینگ و اصلاحات قبلی لغو/پیوست/Worker.
> - CI از API شبیه‌سازی‌شده تلگرام استفاده می‌کند. تست زنده با Test Bot، wake واقعی Muse، بازیابی restart VM، پذیرش Windows Desktop/Task Scheduler و تطبیق Worker دیپلوی‌شده با سورس هنوز تأیید نشده‌اند.
> - **نه Exactly-once و نه At-least-once تضمین نمی‌شود.** نتیجه مبهم ممکن است برای بررسی اپراتور park شود؛ crash اطراف پذیرش پیام توسط تلگرام همچنان می‌تواند باعث گم‌شدن یا تکرار شود.
> - در VM مستندشده Muse، daemon و worker هر دو هویت root دارند؛ مجوز فایل توکن را از worker جدا نمی‌کند. صف، تاریخچه و مدیا روی دیسک متن‌واضح‌اند.
> - Fast Path پیش‌فرض خاموش است. مسیر remote متن و تاریخچه را از VM خارج می‌کند. محدودیت تعداد درخواست تضمین‌کننده صورتحساب نیست.
> - این شاخه کاندید سخت‌سازی است؛ ادعای نمره ۹٫۵ یا آمادگی Production ندارد. `PRODUCTION_HARDENING_REPORT.md` و `RELEASE_CHECKLIST.md` را ببین.
## چطور کار می‌کند؟

</div>

```text
Telegram user ──message──▶ daemon ──▶ queue/requests/<id>.json
hook (every 5s) ──claims──▶ {"wake": true, "request_ids": [...]} ──▶ agent worker
agent worker ──▶ queue/replies/<id>.json ──▶ daemon ──▶ Telegram user
```

<div dir="rtl" lang="fa">

- **دیمن + صف فایل:** فایل `daemon.py` (پایتون 3.11+، فقط کتابخانه استاندارد) با `getUpdates` پیام‌ها را می‌گیرد، allowlist را اعمال می‌کند، مدیا را دانلود و آلبوم‌ها را یکی می‌کند و پاسخ‌ها و پیام‌های خروجی صف را تحویل می‌دهد.
- **هوک بیدارباش ۵ ثانیه‌ای:** هوک درخواست‌های در صف را به‌صورت اتمیک claim می‌کند و یک آبجکت JSON چاپ می‌کند. روی `{"wake": false}` هیچ ورکری بیدار نمی‌شود و روی `{"wake": true, ...}` یک ورکر با شناسه درخواست‌های claimشده بیدار می‌شود.
- **همزمانی محدود:** حداکثر `max_workers` درخواست هم‌زمان claim می‌شود (پیش‌فرض **۲**). هر claim یک lease به مدت `lease_seconds` است (پیش‌فرض **۳۰۰ ثانیه**) که از mtime فایل claim حساب می‌شود؛ ورکر باید claim خودش را فوری و دست‌کم هر ۶۰ ثانیه touch کند، وگرنه ورکر دیگری همان درخواست را پس می‌گیرد و ممکن است پاسخ تکراری شود.
- **لایه دوم keepalive:** هوک ۵ ثانیه‌ای دیمن مرده یا کهنه را احیا می‌کند؛ یک keepalive مستقل ۵ دقیقه‌ای (cron/systemd timer در لینوکس، Task Scheduler در Windows، با `--keepalive-only`) حتی اگر هوک یا رانتایم خوابیده باشد دیمن را برمی‌گرداند. keepalive هرگز درخواست claim نمی‌کند. وقتی supervisor مالک دیمن است (`--daemon-managed`)، دیمن هنگ‌کرده — heartbeat هر نخ در `status.json` از آستانه گذشته باشد — با احراز هویت از `daemon.instance.lock` کشته می‌شود تا supervisor آن را ری‌استارت کند؛ systemd علاوه بر آن watchdog بومی دارد (`Type=notify`). تسک‌های Task Scheduler فقط وقتی کاربر لاگین است اجرا می‌شوند (Interactive logon).
- **هر توکن فقط یک پولر:** یک توکن بات را در دو جا اجرا نکن؛ تلگرام خطای `409 Conflict` می‌دهد و پیام‌ها گم یا تکراری می‌شوند. برای هر نصب یک بات جدا بساز.

## امکانات

- **Allowlist دوطرفه:** ورودی فقط از `allowed_user_ids` و فقط در چت خصوصی خودشان یا چت صریحاً فهرست‌شده در `allowed_chat_ids` (خالی یعنی فقط چت خصوصی، هرگز «هر گروهی که بات در آن است»). خروجی — پاسخ، پیام پیش‌دستانه و action — فقط به چت‌های مجاز می‌رود (چت‌های مجاز + چت خصوصی کاربران مجاز) و بقیه در `queue/failed/` پارک می‌شوند.
- **دستورات:** `/start` و `/help` و `/status` (خلاصه صف، claim و heartbeat) و `/cancel` (توقف فوری؛ tombstone پاسخ دیررس را سرکوب می‌کند و داخل تاپیک فروم فقط همان تاپیک را کنسل می‌کند) و `/rich` (قالب‌بندی دوباره متن بعد از دستور — یا پیام ریپلای‌شده — به‌صورت پیام Rich، بر اساس خود محتوا).
- **یکی کردن آلبوم:** عکس/ویدیوهای یک آلبوم (`media_group_id`) با debounce ‏(`album_debounce_ms`، پیش‌فرض ۱۲۰۰ میلی‌ثانیه بعد از آخرین آیتم) جمع می‌شوند و به‌صورت **یک** درخواست با همه آیتم‌ها به ورکر می‌رسند، حداکثر `album_max_items` آیتم (پیش‌فرض ۱۰)؛ آیتم اضافه دور ریخته نمی‌شود و درخواست تجمیعی بعدی را شروع می‌کند.
- **پیام Rich رسمی (Bot API 10.5):** پاسخ با `"rich": true` با `sendRichMessage` فرستاده می‌شود (`rich_message` به‌صورت markdown/html/blocks و `is_rtl` از `rich_rtl`). اگر تلگرام یک بخش Rich را رد کند، همان بخش به متن ساده fallback می‌کند تا پاسخ حتماً برسد.
- **استریم draft، فقط چت خصوصی:** با `streaming_enabled` ورکر می‌تواند پیشرفت کار را با `sendRichMessageDraft` استریم کند. draft پیش‌نمایش موقت است و فقط به چت **خصوصی** کاربر مجاز می‌رود، هرگز به گروه. با `draft_can_stop`، ‏draft شامل `can_stop` می‌شود تا تلگرام دکمه Stop بومی خودش را نشان دهد؛ آپدیت `stopped_message_generation` حاصل از آن، درخواست را tombstone می‌کند و هر draft/پاسخ دیررس را سرکوب می‌کند. پاسخ نهایی همچنان به‌صورت پیام عادی (Rich یا ساده) فرستاده می‌شود.
- **Inline query:** پیش‌فرض `inline_mode: "disabled"` است (پاسخ خالی؛ متن inline که در هر چتی تایپ شود به ورکر نمی‌رسد مگر خودت فعالش کنی). حالت `"echo"` به کاربر مجاز فوری با echo همان متن جواب می‌دهد و غریبه‌ها در همه حالت‌ها پاسخ خالی می‌گیرند. حالت `"queue"` پرسش را برای ورکر در صف می‌گذارد اما حداکثر `inline_answer_timeout_seconds` (پیش‌فرض ۸ ثانیه) منتظر می‌ماند و بعد با پاسخ fallback جواب می‌دهد تا رابط inline هنگ نکند؛ پاسخ دیررس ورکر دور ریخته می‌شود و به چت خصوصی پست نمی‌شود. حالت `"disabled"` پاسخ خالی می‌دهد.
- **پیام ویرایش‌شده:** حالت `edited_message_mode: "ignore"` (پیش‌فرض) یعنی ویرایش هرگز کار تازه‌ای شروع نمی‌کند. حالت `"queue"` ویرایش را به‌صورت یک درخواست تازه و مشخصاً علامت‌خورده در صف می‌گذارد؛ در این حالت پاسخ تکراری ممکن است.
- **تاریخچه کوتاه:** هر درخواست تاریخچه اخیر همان چت/تاپیک را همراهش دارد: `history_limit` پیام (پیش‌فرض **۴**)، هر پیام حداکثر `history_char_cap` کاراکتر (پیش‌فرض **۶۰۰**)، با سقف کلی `history_max_total_chars` و پاک‌سازی بر اساس `history_retention_days`.
- **محدودیت outbox:** پیوست خروجی باید بعد از حل شدن symlink هم داخل `attachment_root` باشد (پیش‌فرض `outbox/`). فایل‌های خود بریج — کانفیگ، لاگ، تاریخچه، state و صف — همیشه ممنوع‌اند، حتی اگر `attachment_root` اشتباهاً روی پوشه بریج تنظیم شده باشد.
- **نگهداری (retention):** مدیای دانلودشده، تحویل‌های ناموفق و تاریخچه بعد از `media_retention_days` و `failed_retention_days` و `history_retention_days` پاک می‌شوند (پیش‌فرض‌ها ۷ و ۷ و ۳۰ روز؛ مقدار `0` پاک‌سازی آن دسته را خاموش می‌کند و دیسک تا وقتی خودت پاک کنی پر می‌شود).
- **سیاست انواع آپدیت:** هر نوع آپدیت رسمی یک سیاست صریح دارد (صف / فقط اعلان / پشتیبانی‌نشده؛ جدول در [ARCHITECTURE.md](ARCHITECTURE.md)). پاسخ callback اینلاین پیام اینلاین را ویرایش می‌کند، callback بازی با `game_url` جواب داده می‌شود، درخواست عضویت با actionهای `approve_join`/`decline_join` پاسخ می‌گیرد و پیام business روی همان `business_connection_id` جواب داده می‌شود. **Widget پشتیبانی نمی‌شود** (`widget_query`/`shared_widget_query` هرگز درخواست نمی‌شوند؛ مهلت ~۱۵ ثانیه‌ای `answerWidgetQuery` و `sign_data` با مدل صف+ورکر سازگار نیست)؛ پست کانال، guest message، shipping/pre-checkout و managed-bot هم پشتیبانی نمی‌شوند.
- **فایل وضعیت:** دیمن `status.json` را اتمیک می‌نویسد (heartbeat هر نخ، آخرین poll موفق/خطا، شمارنده‌های صف، قدیمی‌ترین درخواست، pid/uptime/نسخه/offset؛ بدون secret) و `/status` از همان می‌خواند و stale را stale گزارش می‌کند.
- **آپدیت خام پیش‌فرض خاموش است:** با `store_raw_updates: false` فقط payload نرمال‌شده درخواست ذخیره می‌شود؛ فعال کردنش آپدیت خام تلگرام را هم در فایل صف نگه می‌دارد (متن ساده بیشتر روی دیسک — [SECURITY.md](SECURITY.md) را بخوان).

## شروع سریع

۱. با [@BotFather](https://t.me/BotFather) یک بات بساز و شناسه عددی کاربری تلگرامت را پیدا کن (عدد است، نه یوزرنیم).

۲. فایل `config.example.json` را به `config.json` کپی کن و `allowed_user_ids` را به‌صورت عدد JSON تنظیم کن. سپس یا حالت مستقیم را با `TELEGRAM_BOT_TOKEN` فعال کن، یا پروکسی تک‌Worker را طبق [MIGRATION_GUIDE.md](MIGRATION_GUIDE.md) پیکربندی کن.

۳. هوک بیدارباش ۵ ثانیه‌ای و keepalive ‏۵ دقیقه‌ای پلتفرمت را ثبت کن؛ لینوکس: `scripts/linux/install.sh` (یونیت‌های systemd) یا cron؛ ویندوز: `scripts/windows/install-task.ps1` (Task Scheduler). گام‌های کامل و پیش‌نیازها (پایتون 3.11+، systemd 240+، ویندوز 10 22H2/11) در [INSTALL.md](INSTALL.md) است.

۴. بدون باز کردن اپ ایجنت به بات پیام بده؛ درخواست باید در `queue/requests/` ظاهر شود، ورکر بیدار شود و پاسخ در تلگرام برسد. (همین جریان زنده دقیقاً بخشی است که در محیط توسعه هنوز بررسی نشده — بخش «وضعیت» بالا را ببین.)

## Muse Secure VM

اجرا داخل Muse Secure VM یک استقرار جداست: هوک Muse (اسکریپت Bash inline، ‏`poll_interval_secs=5`، ‏`script_timeout_secs=60`، ثبت از مسیر چت — ثبت دستی از UI مستند نیست) فایل `hooks/muse-hook.sh` را اجرا می‌کند که دیمن را احیا و در هر بیدارباش یک درخواست claim می‌کند (`MAX_WORKERS=1`، ‏`LEASE=900`)؛ pollهای بیکار با `silent` تمام می‌شوند و کسی را بیدار نمی‌کنند، پس لایه keepalive/cron استفاده نمی‌شود. ورکر از پرامپت ثابت `hooks/muse-worker-prompt.md` پیروی می‌کند؛ نصب با `scripts/muse/install-muse.sh` است. طبق معماری عملیاتی گزارش‌شده، توکن واقعی بات فقط در Secret مربوط به Cloudflare Worker است؛ VM فقط `TELEGRAM_PROXY_SECRET` و Secret مسیر AI را دارد، نه توکن بات یا Cloudflare API Token. بااین‌حال Worker هم‌هویت می‌تواند shared secretها را بخواند و از قابلیت‌های آن‌ها استفاده کند. نسخه عملیاتی گزارش‌شده `d2f19ea` هنوز دسترسی گسترده به Bot API دارد؛ Worker سخت‌سازی‌شده این PR تا زمان Deploy و پیکربندی صریح، روی محیط زنده فعال نیست. نسخه PR برای state امنیتی از Durable Object با SQLite و تراکنش اتمیک استفاده می‌کند، نه KV برای هر درخواست؛ سهمیه‌های پلن Free در صورت عبور باعث خطا می‌شوند، نه هزینه اضافه. جزئیات در [MUSE_SECURITY.md](MUSE_SECURITY.md) است. پیش‌فرض `inline_mode` برابر `"disabled"` است. روش کامل، برچسب‌های شواهد و فهرست صادقانه NOT TESTED در [MUSE_SETUP.md](MUSE_SETUP.md)، [MUSE_RUNTIME_COMPATIBILITY.md](MUSE_RUNTIME_COMPATIBILITY.md)، [MUSE_TEST_MATRIX.md](MUSE_TEST_MATRIX.md) و [MUSE_LIMITATIONS.md](MUSE_LIMITATIONS.md) است. تست‌های این شاخه: 305 unittest + ‏38 چک offline؛ CI نهایی شاخه [run #31، تلاش دوم](https://github.com/utra1377Atomic/telegram-muse-bridge/actions/runs/51766640115) هر ۹ Job سبز شد.

## مسیر سریع اختیاری (پیش‌فرض خاموش)

مسیر صف و ورکر Muse بدون تغییر، مسیر اصلی و fallback باقی می‌ماند. مسیر
اختیاری Fast Path برای متن واجد شرایط از API سازگار OpenAI استفاده می‌کند
(Cloudflare Workers AI، Groq، OpenRouter یا سرور محلی llama.cpp). این قابلیت
تا فعال‌کردن `fast_path_enabled` خاموش است؛ هدایت دستی با `/fast` و `/muse` انجام می‌شود.

- **حریم خصوصی:** در Provider راه‌دور، متن پیام و تاریخچه اخیر از VM خارج
  می‌شوند؛ سیاست داده و نگهداری Provider را پیش از استفاده بررسی کن.
- **کلید:** `FAST_PATH_API_KEY` را در config، hook، Git یا تلگرام نگذار.
  در POSIX فایل `.fast-path.env` فقط با مالک daemon و مجوز 0600 پذیرفته
  می‌شود؛ در Windows این فایل نادیده گرفته می‌شود. در Muse Secure VM
  چون daemon و worker هر دو root هستند، worker همچنان به کلید دسترسی دارد.
- **هزینه:** سقف پیش‌فرض ۱۵۰ درخواست روزانه، سقف Neuron یا تضمین صورتحساب
  صفر نیست. سهمیه رایگان Workers AI برابر ۱۰٬۰۰۰ Neuron روزانه است؛ مصرف
  به متن ورودی و خروجی بستگی دارد. روی پلن Paid مصرف بیشتر قابل پرداخت است.
- **بازگشت:** خطا، timeout، 429/503 یا تمام‌شدن سهمیه محلی مسیر را به Muse
  برمی‌گرداند؛ در حالت بیکار هیچ API هوش مصنوعی فراخوانی نمی‌شود.

راهنما: [MIGRATION_GUIDE.md](MIGRATION_GUIDE.md)،
[PROVIDER_COMPARISON.md](PROVIDER_COMPARISON.md)،
[PERFORMANCE_REPORT.md](PERFORMANCE_REPORT.md).
## پیکربندی

همه کلیدها در `config.json` هستند (نمونه در `config.example.json`)؛ اعتبارسنجی شروع سخت‌گیر است و با توکن placeholder، allowlist خالی/غیرعددی یا مقدار بیرون از بازه، با پیام واضح می‌ایستد.

| کلید | پیش‌فرض | معنی |
|---|---|---|
| `allowed_user_ids` | — (اجباری) | شناسه عددی کاربران مجاز تلگرام |
| `allowed_chat_ids` | `[]` | چت گروهی/فرومی مجاز اضافه؛ خالی یعنی فقط خصوصی |
| `bot_token` | `""` | فقط حالت مستقیم؛ در حالت Proxy خالی می‌ماند و `TELEGRAM_PROXY_SECRET` در محیط دیمن است |
| `telegram_api_base` | `https://api.telegram.org` | برای پروکسی تک‌Worker برابر `https://<worker>/tg` قرار می‌گیرد |
| `queue_dir` | `./queue` | پوشه صف (requests/replies/claims/drafts/outbound/failed/media) |
| `attachment_root` | `outbox` | تنها ریشه مجاز پیوست خروجی |
| `history_limit` / `history_char_cap` | `4` / `600` | تعداد پیام تاریخچه / سقف کاراکتر هر پیام |
| `history_max_total_chars` | `20000` | سقف کلی اندازه تاریخچه |
| `history_retention_days` | `30` | پاک کردن تاریخچه قدیمی‌تر از این (`0` یعنی نگه دار) |
| `media_retention_days` / `failed_retention_days` | `7` / `7` | پاک کردن مدیا / فایل failed (`0` یعنی نگه دار) |
| `max_workers` | `2` | حداکثر درخواست claimشده هم‌زمان |
| `max_pending_requests` | `1000` | سقف صف؛ هنگام پرشدن، update تلگرام ACK نمی‌شود و پس از آزادشدن ظرفیت دوباره دریافت می‌شود |
| `request_ttl_seconds` | `604800` | عمر درخواست‌های بدون claim (۷ روز)؛ موارد منقضی tombstone و در `queue/failed/` آرشیو می‌شوند؛ مقدار ۰ انقضا را غیرفعال می‌کند |
| `lease_seconds` | `300` | lease ‏claim بر اساس mtime فایل claim |
| `hook_interval_seconds` | `5` | فاصله poll هوک بیدارباش (در استقرار Muse فقط نمایشی است؛ `poll_interval_secs` هوک ملاک است) |
| `album_debounce_ms` / `album_max_items` | `1200` / `10` | انتظار تجمیع آلبوم / آیتم در هر درخواست |
| `edited_message_mode` | `"ignore"` | ‏`"ignore"` یا `"queue"` |
| `inline_mode` | `"disabled"` | ‏`"disabled"` (پیش‌فرض) یا `"echo"` یا `"queue"` |
| `inline_answer_timeout_seconds` | `8` | حداکثر انتظار برای پاسخ inline صف‌شده |
| `streaming_enabled` | `true` | اجازه استریم `sendRichMessageDraft` (فقط خصوصی) |
| `draft_can_stop` | `true` | فرستادن `can_stop` تا کاربر بتواند تولید را متوقف کند |
| `store_raw_updates` | `false` | نگه داشتن آپدیت خام تلگرام در فایل صف |
| `delivery_transient_max_attempts` / `delivery_transient_max_seconds` | `60` / `86400` | بودجهٔ retry خطاهای گذرای تحویل (5xx / شبکهٔ پیش از ارسال) |
| `allow_hardlinked_attachments` | `false` | اجازهٔ فایل hardlink در outbox (hardlink به فایل‌های بریج همیشه رد است) |
| `thinking_indicator` | `"typing"` | `"typing"` (وضعیت نوشتن تلگرام و تمدید حین پردازش)، `"message"` (پیام قدیمی thinking)، یا `"off"` |
| `thinking_text` | `"thinking..."` | فقط وقتی `thinking_indicator: "message"` باشد |
| `rich_rtl` | `false` | مقدار `is_rtl` پیام و draft ریچ |
| `max_download_mb` / `max_upload_mb` | `20` / `50` | سقف اندازه هر فایل مدیا |
| `max_media_cache_mb` | `512` | سقف کلی cache مدیای دانلودشده؛ با پرشدن فضا دانلودها pending می‌مانند و بدون مصرف تلاش خطای دانلود، بعداً retry می‌شوند |
| `game_url` | `""` | آدرس https پاسخ به callback بازی؛ خالی یعنی بازی با «پیکربندی نشده» جواب داده می‌شود |
| `bot_commands` | start/help/status/cancel/rich | منوی دستورات (ثبت منو کل منو را بازنویسی می‌کند) |

## قالب پاسخ ورکر

ورکر بیدارشده اول `queue/claims/<id>.claim` را touch می‌کند (و دست‌کم هر ۶۰ ثانیه)، بعد `queue/requests/<id>.json` را می‌خواند و در پایان `queue/replies/<id>.json` را اتمیک می‌نویسد (فایل موقت در همان پوشه + rename). اگر فایل درخواست دیگر وجود ندارد یعنی کنسل شده؛ چیزی ننویس. `chat_id` را ننویس تا پاسخ به همان چت درخواست برود. `claim_token` دقیقِ داخل instruction را در پاسخ کپی کن؛ الزامی است و بدون آن daemon پاسخ را کهنه تشخیص می‌دهد، park می‌کند و هرگز تحویل نمی‌دهد.

</div>

```json
{
  "text": "hello",
  "rich": false,
  "claim_token": "<exact claim_token from the instruction>",
  "reply_to_message_id": 42,
  "buttons": [[{"text": "OK", "callback_data": "ok"}]],
  "attachments": [{"type": "photo", "file_path": "/path/to/bridge/outbox/img.jpg"}]
}
```

<div dir="rtl" lang="fa">

پیام پیش‌دستانه یک فایل JSON در `queue/outbound/` است با `chat_id` مجاز و `text`؛ پیوست و action هم همان قواعد بالا را دارند.

## امنیت در یک پاراگراف

صف روی دیسک متن ساده است، ورکر یک LLM است که محتوای نامطمئن تلگرام را می‌خواند و هر کسی که بتواند در صف بنویسد می‌تواند به چت‌های مجاز پیام بفرستد و از `outbox/` فایل بفرستد — اما نمی‌تواند به چت دلخواه پیام بدهد یا فایل بیرون از `outbox/` (از جمله کانفیگ و توکن) را attach کند. توکن را در secret store نگه دار، ورکر را با حداقل دسترسی اجرا کن و قبل از نصب [SECURITY.md](SECURITY.md) را بخوان.

## منشأ و مجوز

بر پایه [bni016/telegram-muse-bridge](https://github.com/bni016/telegram-muse-bridge) با مجوز MIT ساخته شده است. این پروژه هم مجوز MIT دارد؛ [LICENSE](LICENSE) را ببین.

</div>
