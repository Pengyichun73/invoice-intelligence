"""单轮独立多分支验收；恢复命令支持中断后显式重入。"""

import sys

from branch_acceptance.controller import main

if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    main()
