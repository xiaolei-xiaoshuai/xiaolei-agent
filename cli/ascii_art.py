"""ASCII艺术模块

2026-10-26 无头化批 C: 艺术字数据提升为模块级常量 ART
（CUI 菜单与 Web 无头适配 api/routes/session_adapter.py 的 /art 共享同一单源;
class 方法只保留 print 侧——无头路径直接取 ART[key] 拼纯文本, 不经过 console/print）。
"""

ART = {
    "cat": "\n  /\\_/\\  \n ( o.o ) \n  > ^ <\n",
    "dog": "\n  \\__/  \n  (oo)  \n  /------\\\n /        \\\n|          |\n \\        /\n  ------  \n",
    "rocket": "\n     **\n    ****\n   ******\n  ********\n **********\n************\n     ||\n     ||\n    ===\n",
}


class ASCIIArt:
    @staticmethod
    async def show_cat():
        """显示猫咪ASCII艺术"""
        print("\n🐱 猫咪")
        print(ART["cat"])

    @staticmethod
    async def show_dog():
        """显示狗狗ASCII艺术"""
        print("\n🐶 狗狗")
        print(ART["dog"])

    @staticmethod
    async def show_rocket():
        """显示火箭ASCII艺术"""
        print("\n🚀 火箭")
        print(ART["rocket"])
