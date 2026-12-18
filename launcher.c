// LosslessCutter portable launcher: starts the bundled pythonw.exe with
// "-m losslesscutter", forwarding any arguments (e.g. a video file path).
#define UNICODE
#define _UNICODE
#include <windows.h>
#include <shellapi.h>
#include <wchar.h>
#include <stdlib.h>

static BOOL append_quoted(wchar_t *dst, size_t cap, const wchar_t *arg) {
    /* Standard Windows command-line quoting: backslashes are literal
       except before a quote, where they must be doubled, and a quote
       itself is escaped with a backslash. Without the doubling, an
       argument ending in a backslash (e.g. a folder path) escaped
       the closing quote and merged with the next argument. */
    size_t len = wcslen(dst);
    if (len + 1 < cap) { dst[len++] = L'"'; dst[len] = 0; }
    size_t backslashes = 0;
    for (const wchar_t *p = arg; ; p++) {
        if (*p == L'\\') {
            backslashes++;
            continue;
        }
        if (*p == L'"' || *p == 0) {
            size_t emit = backslashes * 2 + (*p == L'"' ? 1 : 0);
            while (emit-- > 0 && len + 1 < cap) {
                dst[len++] = L'\\'; dst[len] = 0;
            }
            backslashes = 0;
            if (*p == 0) break;
        } else {
            while (backslashes-- > 0 && len + 1 < cap) {
                dst[len++] = L'\\'; dst[len] = 0;
            }
            backslashes = 0;
        }
        if (len + 1 < cap) { dst[len++] = *p; dst[len] = 0; }
    }
    if (len + 1 < cap) { dst[len++] = L'"'; dst[len] = 0; }
    if (len + 1 < cap) { dst[len++] = L' '; dst[len] = 0; }
    /* FALSE when anything was truncated: launching with a
       silently corrupted argument is worse than an error. The
       exact-fit case (len + 1 == cap after the trailing space)
       still counts as fit only if the closing quote landed;
       require room to spare. */
    return len + 1 < cap;
}

int WINAPI wWinMain(HINSTANCE hInst, HINSTANCE hPrev, PWSTR lpCmd, int nShow) {
    (void)hInst; (void)hPrev; (void)lpCmd; (void)nShow;
    wchar_t dir[MAX_PATH];
    DWORD n = GetModuleFileNameW(NULL, dir, MAX_PATH);
    if (n == 0 || n >= MAX_PATH) return 1;
    wchar_t *slash = wcsrchr(dir, L'\\');
    if (slash) *slash = 0;

    wchar_t pythonw[MAX_PATH];
    /* _snwprintf does not guarantee null termination on truncation
       (a portable folder near MAX_PATH), so terminate explicitly
       and treat truncation as not-found. */
    int written = _snwprintf(pythonw, MAX_PATH, L"%s\\pythonw.exe", dir);
    pythonw[MAX_PATH - 1] = 0;
    if (written < 0 || written >= MAX_PATH ||
        GetFileAttributesW(pythonw) == INVALID_FILE_ATTRIBUTES) {
        MessageBoxW(NULL, L"pythonw.exe not found next to LosslessCutter.exe.\nKeep all files of the portable folder together.",
                    L"LosslessCutter", MB_OK | MB_ICONERROR);
        return 1;
    }

    static wchar_t cmd[32768];
    cmd[0] = 0;
    BOOL fits = append_quoted(cmd, 32768, pythonw);
    if (wcscat_s(cmd, 32768, L"-m losslesscutter ") != 0) fits = FALSE;

    int argc = 0;
    PWSTR *argv = CommandLineToArgvW(GetCommandLineW(), &argc);
    if (argv) {
        for (int i = 1; i < argc; i++)
            if (!append_quoted(cmd, 32768, argv[i])) fits = FALSE;
        LocalFree(argv);
    }
    if (!fits) {
        MessageBoxW(NULL, L"The command line is too long to launch LosslessCutter with these arguments.",
                    L"LosslessCutter", MB_OK | MB_ICONERROR);
        return 1;
    }

    STARTUPINFOW si; PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof(si)); si.cb = sizeof(si);
    ZeroMemory(&pi, sizeof(pi));
    if (!CreateProcessW(pythonw, cmd, NULL, NULL, FALSE, 0, NULL, NULL, &si, &pi)) {
        MessageBoxW(NULL, L"Failed to start the bundled Python runtime.",
                    L"LosslessCutter", MB_OK | MB_ICONERROR);
        return 1;
    }
    WaitForSingleObject(pi.hProcess, INFINITE);
    DWORD code = 0;
    GetExitCodeProcess(pi.hProcess, &code);
    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
    return (int)code;
}
