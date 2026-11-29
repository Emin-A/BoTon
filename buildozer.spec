[app]

# (str) Title of your application
title = BoTon Control

# (str) Package name
package.name = botoncontrol

# (str) Package domain (needed for android/ios packaging)
package.domain = org.emin

# (str) Source code where the main.py live
source.dir = .

# (list) Source files to include (python, html, json, images)
source.include_exts = py,png,jpg,kv,atlas,html,json

# (list) Application requirements
# Modules to package inside APK: Python 3, requests for GitHub/Google APIs
requirements = python3,requests,urllib3,certifi,idna

# (str) Application version
version = 1.0.0

# (list) Permissions
android.permissions = INTERNET,
    ACCESS_NETWORK_STATE

# (str) Supported orientation (one of landscape, sensorLandscape, portrait or all)
orientation = portrait

# (bool) Indicate if the application should be fullscreen or not
fullscreen = 0

# (list) List of service to declare
# services = MyServiceName:./service.py

# (int) Target Android API
android.api = 33

# (int) Minimum API required
android.minapi = 21

# (list) The Android architectures to build for
android.archs = arm64-v8a, armeabi-v7a

# (bool) Enable AndroidX
android.enable_androidx = True
