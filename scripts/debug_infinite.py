# 故障注入：死循环（验证超时强杀，不挂死服务）
import time

while True:
    time.sleep(0.5)
