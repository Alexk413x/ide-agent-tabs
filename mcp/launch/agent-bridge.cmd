@echo off
where /q py && goto py
where /q python && goto python
where /q python3 && goto python3
echo ide-agent-tabs: Agent Tabs needs Python 3.9 or later. Install it from https://www.python.org/downloads/ and restart the session. 1>&2
exit /b 127
:py
py -3 -I -S "%~dp0bridge.py" %*
exit /b %errorlevel%
:python
python -I -S "%~dp0bridge.py" %*
exit /b %errorlevel%
:python3
python3 -I -S "%~dp0bridge.py" %*
exit /b %errorlevel%
