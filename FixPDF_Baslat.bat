@echo off
chcp 65001 >nul
setlocal
title FixPDF - Akıllı Belge Stüdyosu
pushd "%~dp0" >nul 2>nul

echo.
echo  ============================================================
echo    FixPDF - Satış ve Planlama Belge Stüdyosu (Taşınabilir)
echo    Tamamen çevrimdışı çalışır; belgeleriniz bilgisayarınızda kalır.
echo    Kurulum gerekmez: Python ve Tesseract OCR bu klasörün içindedir.
echo  ============================================================
echo.

if not exist "%~dp0runtime\python.exe" goto :eksik
if not exist "%~dp0app.py" goto :eksik

rem Streamlit'in ilk açılıştaki e-posta sorusunu atla (pencere beklemede kalmasın)
if exist "%USERPROFILE%\.streamlit\credentials.toml" goto :baslat
if not exist "%USERPROFILE%\.streamlit" mkdir "%USERPROFILE%\.streamlit"
echo [general]> "%USERPROFILE%\.streamlit\credentials.toml"
echo email = "">> "%USERPROFILE%\.streamlit\credentials.toml"

:baslat
echo  [FixPDF] Uygulama başlatılıyor, tarayıcınız birazdan açılacak...
echo  [FixPDF] İlk açılış bir dakika kadar sürebilir.
echo  [FixPDF] Kapatmak için bu pencereyi kapatmanız yeterlidir.
echo.
"%~dp0runtime\python.exe" -m streamlit run "%~dp0app.py" --server.address localhost --browser.gatherUsageStats false --server.fileWatcherType none --server.maxUploadSize 500 --client.toolbarMode minimal --runner.magicEnabled false
if errorlevel 1 goto :calisma_hatasi
goto :son

:eksik
echo  [HATA] Program dosyaları bulunamadı.
echo         FixPDF_Portable.zip dosyasını önce bir klasöre tümüyle çıkarın
echo         (sağ tık - Tümünü ayıkla), ardından çıkarılan klasördeki
echo         FixPDF_Baslat.bat dosyasını çalıştırın.
goto :bekle

:calisma_hatasi
echo.
echo  [HATA] Uygulama beklenmedik şekilde kapandı. Yukarıdaki mesajı kontrol edin.

:bekle
echo.
pause

:son
popd >nul 2>nul
endlocal
