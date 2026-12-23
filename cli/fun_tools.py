"""趣味工具模块

2026-10-26 无头化批 C: 文案数据提升为模块级常量 JOKES / FACTS / FORTUNES
（CUI 菜单与 Web 无头适配 api/routes/session_adapter.py 的 /fun 共享同一单源；
class 只保留 print 侧——无头路径直接取常量拼纯文本, 不经过 console/print）。
"""

import random

JOKES = [
    "为什么程序员喜欢黑暗？因为他们是guru！",
    "一只蜗牛爬上了苹果树，树上的毛毛虫问它：你是谁？蜗牛说：我是蜗牛。毛毛虫说：那你为什么背着房子？蜗牛说：因为我是蜗牛啊！",
    "程序员的老婆让他去买牛奶，他回来的时候手里拿着10盒牛奶。老婆问他为什么买这么多，他说：因为超市在搞买一送九的活动！",
    "为什么数学书总是很悲伤？因为它有太多的问题。",
    "一只企鹅走进酒吧，问酒保：你们这里有鱼吗？酒保说：没有。第二天企鹅又来了，问：你们这里有鱼吗？酒保说：没有！第三天企鹅又来了，问：你们这里有鱼吗？酒保说：再问我就用锤子砸你！第四天企鹅又来了，问：你们这里有锤子吗？酒保说：没有。企鹅说：那你们这里有鱼吗？",
]

FACTS = [
    "蜜蜂的翅膀每分钟拍打11400次。",
    "章鱼有三个心脏。",
    "香蕉是浆果，但草莓不是。",
    "月球上有一面美国国旗，但由于没有大气，它已经变成白色了。",
    "人类的大脑在夜间会产生比白天更多的褪黑素。",
]

FORTUNES = [
    "🌟 今日运势：大吉！今天会有好事发生。",
    "⭐ 今日运势：中上！适合尝试新事物。",
    "✨ 今日运势：中平！保持平常心。",
    "🌟 今日运势：小吉！会有意外收获。",
    "⭐ 今日运势：末吉！小心谨慎为妙。",
]


class FunTools:
    """CUI 打印入口（数据用模块级常量, 保持原 static async 调用签名）"""

    @staticmethod
    async def random_joke():
        """随机笑话"""
        print("\n😄 今日笑话")
        print(random.choice(JOKES))

    @staticmethod
    async def random_fact():
        """冷知识"""
        print("\n🧠 冷知识")
        print(random.choice(FACTS))

    @staticmethod
    async def fortune():
        """今日运势"""
        print("\n🔮 今日运势")
        print(random.choice(FORTUNES))
