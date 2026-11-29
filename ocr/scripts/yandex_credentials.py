"""Load Yandex OCR credentials from the environment or Windows Credential Manager."""

import ctypes
import os
import sys
from ctypes import wintypes


TARGET = 'AutomationDocs/Yandex Vision OCR'
GENERIC = 1
LOCAL_MACHINE = 2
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


def save_credentials(api_key, folder_id):
    if sys.platform != 'win32':
        raise OSError('Хранилище учётных данных Windows доступно только в Windows')
    key_bytes = api_key.strip().encode('utf-8')
    folder_id = folder_id.strip()
    if not key_bytes or not folder_id or len(key_bytes) > 2560:
        raise ValueError('Укажите действительные ID каталога и секретный API-ключ')
    library = ctypes.WinDLL('Advapi32', use_last_error=True)
    write = library.CredWriteW
    write.argtypes = [ctypes.POINTER(Credential), wintypes.DWORD]
    write.restype = wintypes.BOOL
    blob = (ctypes.c_ubyte * len(key_bytes)).from_buffer_copy(key_bytes)
    credential = Credential(type=GENERIC, target=TARGET, blob_size=len(blob), blob=blob,
                            persist=LOCAL_MACHINE, username=folder_id)
    try:
        if not write(ctypes.byref(credential), 0):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        ctypes.memset(blob, 0, len(blob))


def configured_credentials():
    api_key = os.environ.get('YANDEX_API_KEY', '').strip()
    folder_id = os.environ.get('YANDEX_FOLDER_ID', '').strip()
    if api_key or folder_id:
        if not api_key or not folder_id:
            raise ValueError('Задайте обе переменные: YANDEX_API_KEY и YANDEX_FOLDER_ID')
        return api_key, folder_id
    return read_saved_credentials()
