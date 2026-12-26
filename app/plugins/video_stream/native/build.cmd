@echo off
setlocal
rem Visual Studio (Build Tools でもよい) を vswhere で探す。C++ の x64 ツールが入っているものだけを選ぶ
set "VSWHERE=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe"
if not exist "%VSWHERE%" goto no_vswhere
set "VSDIR="
for /f "usebackq delims=" %%i in (`"%VSWHERE%" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath`) do set "VSDIR=%%i"
if not defined VSDIR goto no_vs
call "%VSDIR%\VC\Auxiliary\Build\vcvars64.bat" >nul 2>&1
if errorlevel 1 goto no_vcvars
cd /d "%~dp0"
if not exist build mkdir build
set "CLFLAGS=/nologo /EHsc /O2 /MD /std:c++17 /W3 /DNDEBUG /Fo:build\ /Fd:build\"
rem 間隔調整(pacer.h)を作り物の時刻で確かめる。1つでも外れたら DLL を建てない
cl %CLFLAGS% test_pacer.cpp /Fe:build\test_pacer.exe
if errorlevel 1 exit /b 1
build\test_pacer.exe
if errorlevel 1 exit /b 1
cl %CLFLAGS% wgc_pipe.cpp /link /DLL /OUT:build\wgc_pipe.dll /IMPLIB:build\wgc_pipe.lib d3d11.lib dxgi.lib d3dcompiler.lib dwmapi.lib windowsapp.lib user32.lib ole32.lib
if errorlevel 1 exit /b 1
cl %CLFLAGS% vs_preview.cpp /link /DLL /OUT:build\vs_preview.dll /IMPLIB:build\vs_preview.lib d3d11.lib dxgi.lib d3dcompiler.lib user32.lib gdi32.lib
if errorlevel 1 exit /b 1
rem 配るのは native\ の2つの DLL。build\ は中間物なので、建てたら1つ上へ置き直す
copy /y build\wgc_pipe.dll wgc_pipe.dll >nul
copy /y build\vs_preview.dll vs_preview.dll >nul
echo BUILD OK
exit /b 0
:no_vswhere
echo vswhere.exe not found
exit /b 1
:no_vs
echo no Visual Studio with the C++ x64 tools
exit /b 1
:no_vcvars
echo vcvars64 failed
exit /b 1
