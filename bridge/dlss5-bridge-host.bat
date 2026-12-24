@echo off
set "PATH=%~dp0..\bin;%PATH%"
set "SSL_CERT_FILE=%~dp0..\bin\cacert.pem"
"%~dp0..\python\python.exe" -m dlss5_bridge %*
