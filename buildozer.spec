
[app]
title = Epic Gift Boxes
package.name = epicgiftboxes
package.domain = org.epicbox
source.dir = .
source.include_exts = py
version = 1.0

requirements = python3,kivy==2.3.2,requests,telethon,pysocks,pyaes,rsa

p4a.branch = develop

orientation = portrait
fullscreen = 0

android.permissions = INTERNET
android.api = 33
android.minapi = 24
android.archs = arm64-v8a, armeabi-v7a
android.accept_sdk_license = True
android.allow_backup = False

[buildozer]
log_level = 2
warn_on_root = 1
