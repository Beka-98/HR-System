import os
bind = "0.0.0.0:" + os.environ.get("PORT", "10000")
workers = 1
worker_class = "gthread"
threads = 4
timeout = 120
graceful_timeout = 30
max_requests = 3000
max_requests_jitter = 200
accesslog = "-"
errorlog = "-"
access_log_format = '%(m)s %(U)s %(s)s %(b)s %(L)s'
limit_request_line = 2048
limit_request_fields = 30
limit_request_field_size = 4096
