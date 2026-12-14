# XORE FILE MANAGER

## تشغيل محلي
1. `pip install -r requirements.txt`
2. عيّن متغيري `SECRET_KEY` و`ADMIN_PASSWORD`.
3. `python app.py`

## النشر على Render
1. ارفع محتويات المشروع إلى GitHub.
2. في Render اختر New > Blueprint واربط المستودع، أو أنشئ Web Service.
3. Build: `pip install -r requirements.txt`
4. Start: `gunicorn app:app --workers 1 --threads 8 --timeout 120`
5. أضف Environment Variables: `SECRET_KEY` قيمة عشوائية طويلة، و`ADMIN_PASSWORD` كلمة مرور قوية.
6. أضف Persistent Disk على Render (إن كانت خطتك تدعمه) واجعل Mount Path هو `/opt/render/project/src/data`. بدون قرص دائم قد تضيع الملفات عند إعادة النشر أو إعادة تشغيل الخدمة.

## تنبيهات مهمة
- هذا نموذج شخصي بمدير واحد، وليس منصة متعددة المستخدمين.
- تشغيل المشاريع وتنفيذ أوامر الطرفية ينفذان داخل بيئة خدمة Render نفسها. لا تشغّل ملفات غير موثوقة ولا تفتح الموقع للعامة.
- لا توجد عزلة حقيقية للحاويات بين المشاريع. للاستخدام العام تحتاج Runner منفصل مع عزل موارد وصلاحيات.
- ZIP وTAR مدعومة. 7Z عبر py7zr. RAR يعتمد على وجود برنامج unrar/bsdtar في النظام؛ قد لا يعمل على Render حتى تثبيت الأداة النظامية.
- لا ترفع أسراراً أو مفاتيح API إلى مساحة العمل.
