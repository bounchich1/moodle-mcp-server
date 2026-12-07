**Плагин работает только с Codex (Windows).**

Выполните в PowerShell:

```powershell
git clone https://github.com/bounchich1/moodle-mcp-server.git
cd moodle-mcp-server
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

1. В открывшемся терминале войдите в Moodle. Включите `Remember login` для автоматического переподключения.
2. Перезапустите Codex и откройте папку, где будут храниться работы.
3. Вызовите навык: `$moodle-mcp <Название предмета> <лаба>`. (@mooddle и в выпадайке выберите Mooddle labs)
