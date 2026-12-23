<div align="center">

# 🎧 نقاوة | Naqawa
### Music Remover for YouTube

<p align="center">
  <a href="#-english"><b>English</b></a> •
  <a href="#-العربية"><b>العربية</b></a>
</p>

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](https://opensource.org/licenses/MIT)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10+-blue.svg)](https://www.python.org/)
[![AI Model: Demucs v4](https://img.shields.io/badge/AI_Model-Demucs_v4-gold.svg)](https://github.com/facebookresearch/demucs)
[![Platform: Chromium](https://img.shields.io/badge/Platform-Chrome%20%7C%20Edge%20%7C%20Brave-orange.svg)]()
[![Website: Live](https://img.shields.io/badge/Website-Live_Docs-00a86b.svg)](https://naqawa.pages.dev/)

</div>

---

<a name="-english"></a>
## English

> **A 100% free and open-source browser extension to isolate music and instruments from YouTube videos using AI, with video-audio synchronization.**

### ✨ Key Features
- 💻 **Local Processing:** Run directly on your machine using your **CPU** or **NVIDIA GPU (CUDA)** without uploading any data.
- ⚡ **Synchronization (Drift Guard):** Matches video and audio timing even when seeking, scrubbing, or changing playback speed.
- 🧠 **AI-Powered (Demucs v4):** Isolates musical instruments with good accuracy while keeping human vocals clear.
- ☁️ **Cloud Processing Support:** Provides code that enables fast processing using free Google Colab GPUs (Tesla T4 GPU).
- 🖥️ **Windows/Linux Compatibility:** The extension works on Windows 10/11, and most Linux distributions.

### ⚠️ Known Issues & Limitations
- ⏱️ **Slight Audio-Video Sync Delay:** A minor delay in audio/video synchronization may occur when seeking or fast-forwarding the video.
- 🎵 **Residual Music Artifacts:** Some background musical tones/artifacts may still be audible, as AI vocal separation is not 100% perfect.

### 🚀 3-Step Quick Installation (Chrome / Edge / Brave):
1. **Download Extension:** Download the [`naqawa.zip`](https://github.com/saborbz/naqawa/raw/main/naqawa.zip) archive and extract it anywhere on your computer.
2. **Open Extensions Manager:** In your browser, navigate to `chrome://extensions` (or `edge://extensions`).
3. **Load Unpacked:** Enable **Developer mode** in the top corner, click **Load unpacked**, and select the extracted folder.

### ⚠️ Important Note
**Built with AI:** This project was conceptualized, tested, and managed by me, with code generated and debugged with the assistance of AI tools.

### ⚖️ Ethical & Legal Notice (Local Cache)
- **Not a Downloader:** This tool is strictly a real-time in-browser filter, not an audio downloader.
- **Encrypted Storage:** Temporary cached audio files (`.nq`) are encrypted, automatically purged after expiry, and cannot be played with standard media players (VLC, etc.). Tampering with these files for offline hoarding violates the intended purpose of this project.

### 🛡️ License & Branding
The source code is licensed under the [MIT License](./LICENSE).
However, the **Naqawa / نقاوة** name, the **`naqawa.png`** logo, and official branding are **not** covered by the MIT License. See [`TRADEMARK.md`](./TRADEMARK.md) for fork and branding guidelines.

### 📖 Official Website & Interactive Guide:
Visit the official website to explore interactive setup commands and full guides:  
👉 **[https://naqawa.pages.dev/](https://naqawa.pages.dev/)**

---

<a name="-العربية"></a>
<div dir="rtl">

## العربية

> **إضافة متصفح مفتوحة المصدر ومجانية 100% لعزل الموسيقى والآلات عن مقاطع اليوتيوب بالذكاء الاصطناعي مع مزامنة الصوت والصورة.**

### ✨ المميزات الرئيسية
- 💻 **تشغيل محلي بخصوصية مطلقة:** تشغيل مباشر على حاسوبك عبر المعالج (**CPU**) أو كرت الشاشة (**NVIDIA CUDA GPU**) دون رفع أي بيانات.
- ⚡ **المزامنة (Drift Guard):** تطابق بين الفيديو والصوت حتى عند التقديم وتغيير سرعات التشغيل.
- 🧠 **الذكاء الاصطناعي (Demucs v4):** عزل الآلات الموسيقية بدقة جيدة مع الحفاظ على نقاء الصوت البشري.
- ☁️ **دعم التشغيل السحابي:** توفير كود برمجي يسمح بمعالجة سريعة عبر كروت شاشة Google Colab مجاناً (Tesla T4 GPU).
- 🖥️ **توافق Windows/Linux:** تعمل الإضافة على Windows 10 وWindows 11 ومعظم توزيعات Linux.

### ⚠️ المشاكل المعروفة والعيوب الحالية
- ⏱️ **تأخير بسيط في المزامنة:** قد يحدث تأخير بسيط في مزامنة الصوت والصورة عند تقديم الفيديو.
- 🎵 **بقايا نغمات موسيقية:** احتمال سماع بعض البقايا الموسيقية نظراً لأن الذكاء الاصطناعي لا يعزل الموسيقى بنسبة 100%.

### 🚀 طريقة التثبيت في 3 خطوات (Chrome / Edge / Brave):
1. **حمّل الإضافة:** قم بتحميل ملف [`naqawa.zip`](https://github.com/saborbz/naqawa/raw/main/naqawa.zip) وفك الضغط عنه في أي مجلد على جهازك.
2. **افتح إدارة الإضافات:** في متصفحك، توجه إلى الرابط `chrome://extensions` (أو `edge://extensions`).
3. **فعّل وضع المطور:** فعّل **وضع المطور (Developer mode)** من الزاوية العلوية، ثم اضغط على زر **تحميل حزمة غير مضغوطة (Load unpacked)** واختر مجلد الإضافة.

### ⚠️ ملاحظة مهمة
**مبني بمساعدة الذكاء الاصطناعي:** تم وضع فكرة هذا المشروع واختباره وإدارته من قبلي، بينما تم توليد الكود وتصحيح الأخطاء البرمجية بمساعدة أدوات الذكاء الاصطناعي.

### ⚖️ إخلاء مسؤولية واستخدام الكاش المحلي
- **ليست أداة تنزيل:** هذا المشروع مصمم حصرياً كمرشح صوتي لحظي داخل المتصفح، وليس برنامجاً لسحب أو حفظ المقاطع.
- **حماية الكاش:** ملفات التخزين المؤقت (`.nq`) مشفّرة وتُحذف تلقائياً بعد انتهاء صلاحيتها، ولا تعمل على مشغلات الوسائط التقليدية (مثل VLC). محاولة فكها أو استخراجها والاستماع إليها خارج المتصفح تتعارض كلياً مع الغرض الأخلاقي للمشروع.

### 🛡️ الرخصة وحقوق الاسم والشعار
الكود المصدري مرخّص تحت [رخصة MIT](./LICENSE).
أما اسم **نقاوة / Naqawa** وشعار **`naqawa.png`** والهوية الرسمية فليست مشمولة بالرخصة؛ راجع ملف [`TRADEMARK.md`](./TRADEMARK.md) لمعرفة شروط التفريع (`Fork`) واستخدام الهوية.

### 📖 الموقع الرسمي والشرح التفاعلي:
تفضل بزيارة الموقع الرسمي للاطلاع على الشرح التفاعلي وأوامر التثبيت:  
👉 **[https://naqawa.pages.dev/](https://naqawa.pages.dev/)**

</div>
