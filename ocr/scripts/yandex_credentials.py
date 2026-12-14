"""Load Yandex OCR credentials from the environment or Windows Credential Manager."""

import ctypes
import os
import sys
from ctypes import wintypes


TARGET = 'AutomationDocs/Yandex Vision OCR'
GENERIC = 1
ERROR_NOT_FOUND = 1168


class Credential(ctypes.Structure):
    _fields_ = [
        ('flags', wintypes.DWORD), ('type', wintypes.DWORD),
        ('target', wintypes.LPWSTR), ('comment', wintypes.LPWSTR),
        ('last_written', wintypes.FILETIME), ('blob_size', wintypes.DWORD),
        ('blob', ctypes.POINTER(ctypes.c_ubyte)), ('persist', wintypes.DWORD),
        ('attribute_count', wintypes.DWORD), ('attributes', ctypes.c_void_p),
        ('alias', wintypes.LPWSTR), ('username', wintypes.LPWSTR),
    ]


def read_saved_credentials():
    if sys.platform != 'win32':
        return None
    library = ctypes.WinDLL('Advapi32', use_last_error=True)
    read = library.CredReadW
    read.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                     ctypes.POINTER(ctypes.POINTER(Credential))]
    read.restype = wintypes.BOOL
    credential = ctypes.POINTER(Credential)()
    if not read(TARGET, GENERIC, 0, ctypes.byref(credential)):
        code = ctypes.get_last_error()
        if code == ERROR_NOT_FOUND:
            return None
        raise ctypes.WinError(code)
    free = library.CredFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = None
    try:
        value = credential.contents
        return ctypes.string_at(value.blob, value.blob_size).decode('utf-8'), value.username
    finally:
        free(credential)


def configured_credentials():
    api_key = os.environ.get('YANDEX_API_KEY', '').strip()
    folder_id = os.environ.get('YANDEX_FOLDER_ID', '').strip()
    if api_key or folder_id:
        if not api_key or not folder_id:
            raise ValueError('Задайте обе переменные: YANDEX_API_KEY и YANDEX_FOLDER_ID')
        return api_key, folder_id
    return read_saved_credentials()
