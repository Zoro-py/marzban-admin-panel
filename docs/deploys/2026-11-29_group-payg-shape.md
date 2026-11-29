# 2026-11-29 — رفع مشکل انقضای گروه `ghandehari` + اعمال خودکار شکل PAYG برای گروه‌ها

## خلاصهٔ ریشه‌یابی
- در تاریخ `2026-11-26 10:52 UTC` گروه `ghandehari` (`id=5`) از `prepay` به `payg` تغییر کرد، ولی کد بک‌اند فقط در مسیر تکی (`PATCH /api/accounts/{id}/billing` با شرط `not account.group_id`) شکل استاندارد PAYG (`expire=0`, `data_limit=300 GiB`) را در Marzban اعمال می‌کرد و `update_group` / `update_relationship` به Marzban دست نمی‌زدند.
- نتیجه: ۴ عضو گروه (`Iman`, `Doosti`, `naser`, `Dabiran`) با انقضای قدیمی در Marzban `expired` ماندند (یا چند روز بعد منقضی شدند)، و `Ghandehari` (`id=5`) هم به‌صورت نهفته تا `2026-12-12` مهلت داشت.
- روشن کردن `auto-renew` و زدن `payg` روی هر عضو هم بی‌اثر بود؛ چون `auto-renew` در `sync_job.py` فقط برای `prepay` است و `_maybe_settle_payg_cap_hit` عمداً `expired` را بازنمی‌گرداند.

## ۱. اقدام زندهٔ انجام‌شده روی `france-vpn`
- بکاپ قبل از اجرا: `/app/data/manual_backups/pre-ghandehari-payg-shape-20261129-095548.db`
- اجرای اسکریپت `scripts/ledger_fixes_2026-11-29/apply_ghandehari_payg_shape.py --apply`:
  - هر ۵ عضو گروه `5` (`Ghandehari`, `Iman`, `Doosti`, `naser`, `Dabiran`) در Marzban به `expire=0`, `data_limit=300 GiB` تغییر داده شدند و وضعیت هر ۵ نفر هم در Marzban و هم در `vpn.db` برابر `active` شد.
  - بدهی ثبت‌شده و مصرف معوق گروه دقیقاً دست‌نخورده ماند (`posted=825,000`, `pending=36,117.14`, `net=861,117.14`).
  - طبق دستور مالک، `saeed_keivanfar` (`id=98` در گروه `mostafavi`) دست‌نخورده باقی ماند.

## ۲. اصلاح دائمی در گیت (شاخهٔ `fix/group-payg-shape` — هنوز push / دیپلوی نشده)
- **بک‌اند (HIGH):**
  - `backend/app/payg_shape.py`: هلپر مشترک `apply_payg_shape_in_marzban()` با حذف `expire=0` و سقف `300 GiB` (بدون ارسال اجباری `status="active"` تا اکانت‌های `disabled` همچنان غیرفعال بمانند و `expired`/`limited` توسط خود Marzban وصل شوند).
  - `backend/app/routers/groups.py`: فراخوانی در `update_group` هنگام `prepay -> payg` با ایزوله‌سازی شکست هر عضو (`payg_shape_failed` / `payg_shape_applied`).
  - `backend/app/routers/accounts.py`: استفاده از همین هلپر در `update_billing` و `update_relationship` (وقتی حالت مؤثر `prepay -> payg` می‌شود) + نرمال‌سازی `expire == 0 -> None` در `adjust_account`.
  - تست جدید: `backend/tests/test_group_payg_shape.py` (۲۵ چک پاس).
- **فرانت‌اند (LOW):**
  - `AutoRenewSwitch.tsx` + `AccountsPage.tsx`: کم‌رنگ‌کردن و تولتیپِ شفاف روی سوییچ `auto-renew` برای اکانت‌های PAYG.
  - `AccountInspector.tsx`: غیرفعال‌کردن dropdown حالت صورتحساب برای اکانت‌های گروهی (با نمایش دائمِ راهنمای گروه)، هشدارِ بی‌اثربودن `auto-renew` در PAYG، و افزودن دکمهٔ `Never expire` (`set_expire: 0`) در بخش Adjust.
  - `GroupSettingsDialog.tsx`: نمایش توضیحِ صریح هنگام تغییر گروه از `prepay` به `payg`.

## ۳. دیپلوی در انتظار GO مالک
بعد از تأیید و ادغام/پوش شاخه روی سرور `france-vpn`:
1. بکاپ از `/app/data/vpn.db` و `git pull --ff-only`
2. `docker compose up -d --build backend frontend`
3. اسموک روی لاگ `backend` و صفحهٔ اکانت‌های `frontend`.
