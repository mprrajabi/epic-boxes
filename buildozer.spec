[app]
title = Epic Gift Boxes
package.name = epicgiftboxes
package.domain = org.epicbox
source.dir = .
source.include_exts = py
version = 1.0
requirements = python3,kivy==2.3.0,requests,urllib3,chardet,idna,certifi,sqlite3,openssl,telethon,pyaes,rsa,pyasn1,pysocks
orientation = portrait
fullscreen = 0
android.permissions = INTERNET
android.api = 33
android.minapi = 21
android.archs = arm64-v8a, armeabi-v7a
android.accept_sdk_license = True
# keep the Telegram logins inside the phone only (no Google backup)
android.allow_backup = False

[buildozer]
log_level = 2
warn_on_root = 1
