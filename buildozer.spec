[app]
title = ArbitrageBot
package.name = arbitragebot
package.domain = org.arbitrage
source.dir = .
source.include_exts = py,png,jpg,kv,atlas,json
version = 1.0.0

# Dipendenze Python
requirements = python3,kivy,aiohttp,asyncio,attrs,yarl,frozenlist,multidict,charset-normalizer,idna

orientation = portrait
osx.kivy_version = 2.2.1

fullscreen = 0
android.permissions = INTERNET, ACCESS_NETWORK_STATE
android.api = 33
android.minapi = 21
android.ndk = 25b
android.archs = arm64-v8a
android.accept_sdk_license = True

[buildozer]
log_level = 2
warn_on_root = 1
