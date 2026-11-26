# Shad Messenger GUI (GTK4 + Libadwaita)

کلاینت دسکتاپ غیررسمی پیام‌رسان **شاد** (`my.shad.ir`) نوشته‌شده با **Python**، **GTK4** و **Libadwaita**.

> **سلب مسئولیت:** این پروژه یک کلاینت غیررسمی است و هیچ وابستگی رسمی به پیام‌رسان شاد ندارد. اطلاعات نشست (`session.json`) و کش فایل‌ها فقط به‌صورت محلی روی دستگاه شما ذخیره می‌شوند.

## قابلیت‌ها

- تمرکز صرف روی **بخش پیام‌رسان** (بدون بخش‌های اضافی سایت)
- ورود رسمی با **شماره موبایل + کد یک‌بارمصرف (OTP)** و پشتیبانی از **گذرواژه تأیید دومرحله‌ای**
- پیاده‌سازی کامل پروتکل رمزنگاری و امضای نسخهٔ ۶ (`AES-256-CBC`، تبدیل `auth`، تولید کلید `RSA-1024`، رمزگشایی `RSA-OAEP` و امضای `RSA-SHA256`)
- دریافت آنی پیام‌ها و وضعیت تایپ از طریق **WebSocket** (`handShake` + `ping` ۳۰ ثانیه‌ای) + همگام‌سازی خودکار
- رابط کاربری بومی **GTK4 + Adwaita** با پشتیبانی از راست‌به‌چپ (RTL)، تاریخ شمسی، حالت روشن/تاریک، فیلتر گفتگوها (همه / خوانده‌نشده / شخصی / گروه / کانال)، نمایش تصویر، فایل، پاسخ (Reply)، بازارسال (Forward)، نظرسنجی و علامت‌گذاری دستی یا خودکار خوانده‌شدن پیام‌ها

## پیش‌نیازها

این برنامه به پایتون **3.11+** و بسته‌های سیستمی **GTK4**، **Libadwaita** و **PyGObject** نیاز دارد:

**Ubuntu / Debian:**
```bash
sudo apt update
sudo apt install -y python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-gdkpixbuf-2.0
```

**Fedora:**
```bash
sudo dnf install -y python3-gobject gtk4 libadwaita gdk-pixbuf2
```

**Arch Linux:**
```bash
sudo pacman -S python-gobject gtk4 libadwaita gdk-pixbuf2
```

## نصب و اجرا

نصب وابستگی‌های پایتونی (ترجیحاً در محیط مجازی با دسترسی به پکیج‌های سیستمی):

```bash
python3 -m venv --system-site-packages .venv
source .venv/bin/activate
pip install -e .
```

سپس یکی از دستورهای زیر را اجرا کنید:

```bash
shadgui
# یا
python3 run.py
```

## مسیر ذخیرهٔ داده‌های محلی

- نشست احراز هویت و تنظیمات: `~/.config/shadgui/` (`session.json` با دسترسی `0600` و `settings.json`)
- کش فایل‌ها و آواتارها: `~/.cache/shadgui/files/`

## اجرای تست‌ها

```bash
pip install -e ".[dev]"
pytest
```
