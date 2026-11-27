"""供桌面和账户通知共用的本机计算机名，不查询公网地址。"""

from ipaddress import ip_address
import os
import socket


def machine_name():
    try:
        hostname = socket.gethostname()
    except OSError:
        hostname = None
    for value in (hostname, os.environ.get('COMPUTERNAME')):
        if not value or len(value) > 255 or not all(char.isalnum() or char in '-._' for char in value):
            continue
        try:
            ip_address(value)
        except ValueError:
            short_name = value.partition('.')[0]
            if short_name:
                return short_name
    return '未知主机'
