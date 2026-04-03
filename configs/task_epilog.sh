#!/bin/bash
# /etc/slurm/task_epilog.sh
# 每个任务步骤结束后执行，以作业用户权限运行
# 用途：清理每任务临时资源

# 任务级别清理，主要清理由 task_prolog.sh 设置的环境
# 注意：大多数清理工作由 epilog.sh（job 级别）负责

exit 0
