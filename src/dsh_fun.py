# -*- coding: utf-8 -*-
"""DSH Toolbox · Bilingual Fun & Achievement System (zh-CN / en).

Features:
  - Annual holiday easter eggs (8 global holidays in English mode; 19 total in zh-CN mode)
  - 36 achievements across 4 balanced categories (culturally neutral milestones: 10/100/500/777/1000)
  - Daily check-in with streak tracking & daily fortune
  - 5-tier affection progression with full-unlock personality switcher

All state is stored compactly inside `state.json["fun"]` (~2 KB).
"""
import datetime
import hashlib
import time

# ---------------------------------------------------------------------------
# Annual Holiday Definitions
#   scope = "global" -> shown in both English and Chinese modes
#   scope = "zh"     -> shown in Chinese (zh-CN) mode
# ---------------------------------------------------------------------------
FESTIVALS = [
    {
        "id": "new_year",
        "scope": "global",
        "icon": "🎆",
        "name": {"zh-CN": "元旦", "en": "New Year's Day"},
        "dateHint": {"zh-CN": "1月1日", "en": "Jan 1"},
        "mmdd": ["01-01"],
        "quotes": {
            "zh-CN": [
                "🎆 新年快乐喵！基米奈祝主人新的一年所有插件一键全绿、零崩溃、零 431！",
                "新年第一天就要先摸摸本喵沾沾好运对吧？准你多摸三下啦 ✨",
            ],
            "en": [
                "🎆 Happy New Year! May all your plugins stay green with zero crashes and zero 431 errors!",
                "Starting the year with a headpat for good luck? Fine, I'll allow three extra pats ✨",
            ],
        },
    },
    {
        "id": "chuxi",
        "scope": "zh",
        "icon": "🧨",
        "name": {"zh-CN": "除夕", "en": "Lunar New Year's Eve"},
        "dateHint": {"zh-CN": "农历腊月廿九/三十", "en": "Lunar Eve"},
        "exact": ["2026-02-16", "2027-02-05", "2028-01-25", "2029-02-12", "2030-02-02"],
        "quotes": {
            "zh-CN": [
                "🧨 除夕夜快乐！旧年的 bug 和坏会话全被本喵一爪子扫出门外啦~",
                "守岁的时候别忘了吃年夜饭！基米奈就在屏幕角落陪你跨年喵 ♥",
            ],
            "en": [
                "🧨 Happy Lunar New Year's Eve! Every bug from last year has been swept away~",
                "Don't forget a warm reunion dinner! Jiminai is cheering from the corner ♥",
            ],
        },
    },
    {
        "id": "spring",
        "scope": "global",
        "icon": "🧧",
        "name": {"zh-CN": "春节", "en": "Lunar New Year"},
        "dateHint": {"zh-CN": "农历正月初一~初三", "en": "Lunar New Year"},
        "exact": [
            "2026-02-17", "2026-02-18", "2026-02-19",
            "2027-02-06", "2027-02-07", "2027-02-08",
            "2028-01-26", "2028-01-27", "2028-01-28",
            "2029-02-13", "2029-02-14", "2029-02-15",
            "2030-02-03", "2030-02-04", "2030-02-05",
        ],
        "quotes": {
            "zh-CN": [
                "🧧 恭喜发财，小鱼干拿来！哼，看在过年的份上，插件更新和体检本喵包圆啦！",
                "大吉大利！异色瞳猫娘给你拜年咯——愿今年好运像摸头星光一样掉不停 ✦",
            ],
            "en": [
                "🧧 Happy Lunar New Year! Wishing you prosperity, clean builds, and endless good fortune ✦",
                "Bring some snacks and I'll keep every plugin sparkling fresh all year long!",
            ],
        },
    },
    {
        "id": "valentine",
        "scope": "global",
        "icon": "💕",
        "name": {"zh-CN": "情人节", "en": "Valentine's Day"},
        "dateHint": {"zh-CN": "2月14日", "en": "Feb 14"},
        "mmdd": ["02-14"],
        "quotes": {
            "zh-CN": [
                "💕 才、才不是特意在情人节准备甜滋滋的摸头音效呢！勉为其难收下本喵的心意吧喵！",
                "今天只准摸基米奈一只猫，不许去摸别家工具箱哦！(///>_<///)",
            ],
            "en": [
                "💕 I-it's not like I tuned the headpat chimes extra sweet for Valentine's Day or anything!",
                "You're only allowed to pat Jiminai today—no sneaking off to other toolboxes! (///>_<///)",
            ],
        },
    },
    {
        "id": "lantern",
        "scope": "zh",
        "icon": "🏮",
        "name": {"zh-CN": "元宵节", "en": "Lantern Festival"},
        "dateHint": {"zh-CN": "农历正月十五", "en": "Lunar Jan 15"},
        "exact": ["2026-03-03", "2027-02-20", "2028-02-09", "2029-02-27", "2030-02-17"],
        "quotes": {
            "zh-CN": [
                "🏮 元宵节快乐！吃汤圆了吗？基米奈的脸颊可不是糯米团子，不准趁机多捏啦！",
                "灯火阑珊处，本喵的粉金异色瞳可是比花灯还要亮晶晶的哦 ✦",
            ],
            "en": [
                "🏮 Happy Lantern Festival! My cheeks are NOT glutinous rice balls—stop squishing them!",
                "Pink and gold heterochromia shining even brighter than festival lanterns ✦",
            ],
        },
    },
    {
        "id": "womens_day",
        "scope": "zh",
        "icon": "🌸",
        "name": {"zh-CN": "妇女节", "en": "Women's Day"},
        "dateHint": {"zh-CN": "3月8日", "en": "Mar 8"},
        "mmdd": ["03-08"],
        "quotes": {
            "zh-CN": [
                "🌸 春风十里，愿每一份温柔与力量都被好好善待，今天也轻松愉快地用电脑吧喵！",
                "三月花开，工具箱里的健康分也像春天一样全绿生机勃勃~",
            ],
            "en": [
                "🌸 Happy International Women's Day! Wishing warmth, strength, and smooth sailing today!",
                "Spring blossoms everywhere—just like a 100/100 all-green health dashboard~",
            ],
        },
    },
    {
        "id": "april_fools",
        "scope": "global",
        "icon": "🤡",
        "name": {"zh-CN": "愚人节", "en": "April Fools' Day"},
        "dateHint": {"zh-CN": "4月1日", "en": "Apr 1"},
        "mmdd": ["04-01"],
        "quotes": {
            "zh-CN": [
                "🤡 紧急警报：检测到你的 DSH 已被猫猫接管——骗你的啦！愚人节快乐喵哈哈！",
                "今天摸头不会真的把你的插件全换成小鱼干哦……大概吧？(ΦωΦ)",
            ],
            "en": [
                "🤡 ALERT: Your DSH workspace has been taken over by a cat—just kidding! Happy April Fools'!",
                "Patting my head today definitely won't replace your plugins with fish treats... probably? (ΦωΦ)",
            ],
        },
    },
    {
        "id": "qingming",
        "scope": "zh",
        "icon": "🌿",
        "name": {"zh-CN": "清明节", "en": "Qingming Festival"},
        "dateHint": {"zh-CN": "4月4日~5日", "en": "Apr 4–5"},
        "mmdd": ["04-04", "04-05"],
        "quotes": {
            "zh-CN": [
                "🌿 清明时节，春风微暖，愿一切安好；顺手给工具箱跑一次体检，让日常更省心。",
                "草长莺飞四月天，保持清爽好心情与整洁的桌面环境~",
            ],
            "en": [
                "🌿 Gentle spring breeze — wishing you peace and a clean, tidy workspace today.",
                "Fresh spring weather: a calm day to keep everything updated and organized~",
            ],
        },
    },
    {
        "id": "labor_day",
        "scope": "zh",
        "icon": "💪",
        "name": {"zh-CN": "劳动节", "en": "Labor Day"},
        "dateHint": {"zh-CN": "5月1日~3日", "en": "May 1–3"},
        "mmdd": ["05-01", "05-02", "05-03"],
        "quotes": {
            "zh-CN": [
                "💪 劳动节快乐！累活脏活交给一键全量更新和基米奈，你只管放假躺平就好喵！",
                "假期也要记得偶尔来点个每日签到呀，不然猫猫会以为你把我忘啦~",
            ],
            "en": [
                "💪 Happy Labor Day! Let one-click automation do the heavy lifting while you relax!",
                "Drop by for a quick check-in over the holiday so this cat doesn't get lonely~",
            ],
        },
    },
    {
        "id": "childrens_day",
        "scope": "zh",
        "icon": "🎈",
        "name": {"zh-CN": "儿童节", "en": "Children's Day"},
        "dateHint": {"zh-CN": "6月1日", "en": "Jun 1"},
        "mmdd": ["06-01"],
        "quotes": {
            "zh-CN": [
                "🎈 六一快乐！不管多大，在基米奈这里都可以当永远开心撸猫的大儿童喵~",
                "今天特许无限畅捏本喵的丸子头！仅限今天哦，过期不候！(｀・ω・´)",
            ],
            "en": [
                "🎈 Happy Children's Day! Stay curious, stay playful, and enjoy unlimited headpats today~",
                "Special holiday pass granted: squish the twin buns as much as you want! Today only!",
            ],
        },
    },
    {
        "id": "dragon_boat",
        "scope": "zh",
        "icon": "🐉",
        "name": {"zh-CN": "端午节", "en": "Dragon Boat Festival"},
        "dateHint": {"zh-CN": "农历五月初五", "en": "Lunar May 5"},
        "exact": ["2026-06-19", "2027-06-09", "2028-05-28", "2029-06-16", "2030-06-05"],
        "quotes": {
            "zh-CN": [
                "🐉 端午安康！你是甜粽派还是咸粽派？本喵是小鱼干鲜肉粽派喵！",
                "愿你的 DSH 像龙舟一样顺风顺水、一路全绿不卡壳 ✨",
            ],
            "en": [
                "🐉 Happy Dragon Boat Festival! Sweet or savory zongzi? I'm strictly team dried-fish!",
                "May your workflow glide as smoothly as a racing dragon boat ✨",
            ],
        },
    },
    {
        "id": "qixi",
        "scope": "zh",
        "icon": "🌌",
        "name": {"zh-CN": "七夕节", "en": "Qixi Festival"},
        "dateHint": {"zh-CN": "农历七月初七", "en": "Lunar Jul 7"},
        "exact": ["2026-08-19", "2027-08-08", "2028-08-26", "2029-08-16", "2030-08-05"],
        "quotes": {
            "zh-CN": [
                "🌌 七夕快乐！鹊桥上的星光可没本喵发饰上的四角星闪亮呢——今晚也要一起看星星吗？",
                "星河滚烫，幸好基米奈一直驻守在你的桌面上陪着你哦 ♥",
            ],
            "en": [
                "🌌 Happy Qixi Festival! Even the Milky Way isn't as sparkly as my star hairpins tonight~",
                "Under a sky full of stars, Jiminai is always right here on your desktop ♥",
            ],
        },
    },
    {
        "id": "mid_autumn",
        "scope": "zh",
        "icon": "🌕",
        "name": {"zh-CN": "中秋节", "en": "Mid-Autumn Festival"},
        "dateHint": {"zh-CN": "农历八月十五", "en": "Lunar Aug 15"},
        "exact": ["2026-09-25", "2027-09-15", "2028-10-03", "2029-09-22", "2030-09-12"],
        "quotes": {
            "zh-CN": [
                "🌕 中秋快乐！月圆人团圆，吃块月饼再来摸摸圆滚滚 Q 弹的基米奈团子吧喵~",
                "听说对着满月许愿能让电脑永不蓝屏，本喵顺便帮你附魔双倍幸运 ✦",
            ],
            "en": [
                "🌕 Happy Mid-Autumn Festival! Enjoy a mooncake and a bouncy headpat under the full moon~",
                "Wish upon the harvest moon for zero blue screens—plus double cat luck ✦",
            ],
        },
    },
    {
        "id": "national_day",
        "scope": "zh",
        "icon": "🏮",
        "name": {"zh-CN": "国庆节", "en": "China National Day"},
        "dateHint": {"zh-CN": "10月1日~7日", "en": "Oct 1–7"},
        "mmdd": ["10-01", "10-02", "10-03", "10-04", "10-05", "10-06", "10-07"],
        "quotes": {
            "zh-CN": [
                "🏮 国庆长假快乐！七天小长假好好放松，工具箱的更新体检交给基米奈守着就好喵！",
                "假期宅家打游戏、折腾 AI 工具，有基米奈陪着绝不无聊~",
            ],
            "en": [
                "🏮 Happy Golden Week! Take a well-earned break while Jiminai watches over your setup!",
                "Games, side projects, and cozy desktop vibes—zero boredom guaranteed~",
            ],
        },
    },
    {
        "id": "halloween",
        "scope": "global",
        "icon": "🎃",
        "name": {"zh-CN": "万圣节", "en": "Halloween"},
        "dateHint": {"zh-CN": "10月31日", "en": "Oct 31"},
        "mmdd": ["10-31"],
        "quotes": {
            "zh-CN": [
                "🎃 不给小鱼干就捣蛋！Trick or Treat——好吧，给本喵摸三下头也算过关喵！",
                "万圣夜幽灵退散！凡是报错和坏会话，统统被小猫女巫封印掉 ✨",
            ],
            "en": [
                "🎃 Trick or treat! No fish snacks handy? Fine—three gentle headpats will appease this witch cat!",
                "Begone, spooky crashes and corrupted sessions! Sealed away by kitty magic ✨",
            ],
        },
    },
    {
        "id": "singles_day",
        "scope": "zh",
        "icon": "🛍️",
        "name": {"zh-CN": "双十一", "en": "Singles' Day"},
        "dateHint": {"zh-CN": "11月11日", "en": "Nov 11"},
        "mmdd": ["11-11"],
        "quotes": {
            "zh-CN": [
                "🛍️ 双十一剁手节！买啥都可以，但记住：摸基米奈永远免费、零存储、还不收快递费喵！",
                "四个 1 的好日子，祝你的代码和网络都一路顺顺顺顺！",
            ],
            "en": [
                "🛍️ Happy 11.11! Best deal of the day: patting Jiminai is 100% free with zero shipping fees!",
                "Four ones in a row—wishing you quadruple smoothness in code and network!",
            ],
        },
    },
    {
        "id": "winter_solstice",
        "scope": "global",
        "icon": "🥟",
        "name": {"zh-CN": "冬至", "en": "Winter Solstice"},
        "dateHint": {"zh-CN": "12月21日~22日", "en": "Dec 21–22"},
        "mmdd": ["12-21", "12-22"],
        "quotes": {
            "zh-CN": [
                "🥟 冬至大如年！记得吃顿热乎的暖暖身子，别让猫耳朵冻红啦喵~",
                "季节更替，愿温暖与顺遂一直陪伴在你的桌面角落！",
            ],
            "en": [
                "🥟 Happy December Solstice! Wishing you cozy vibes and smooth workflows wherever you are!",
                "Seasons turn, and Jiminai is always right here keeping your desktop tidy ✨",
            ],
        },
    },
    {
        "id": "xmas",
        "scope": "global",
        "icon": "🎄",
        "name": {"zh-CN": "圣诞节", "en": "Christmas"},
        "dateHint": {"zh-CN": "12月24日~25日", "en": "Dec 24–25"},
        "mmdd": ["12-24", "12-25"],
        "quotes": {
            "zh-CN": [
                "🎄 圣诞快乐喵！基米奈偷偷在你的袜子里塞了全年零报错和满血灵感祝福哦~ ✨",
                "叮叮当，叮叮当~ 今天每摸 5 下的星光响铃，都是本喵送给你的圣诞铃铛！",
            ],
            "en": [
                "🎄 Merry Christmas! I tucked a year of zero errors and bright inspiration into your stocking~ ✨",
                "Jingle bells! Every 5th headpat chime today is my special holiday bell just for you!",
            ],
        },
    },
    {
        "id": "new_years_eve",
        "scope": "global",
        "icon": "🥂",
        "name": {"zh-CN": "跨年夜", "en": "New Year's Eve"},
        "dateHint": {"zh-CN": "12月31日", "en": "Dec 31"},
        "mmdd": ["12-31"],
        "quotes": {
            "zh-CN": [
                "🥂 跨年夜快乐！今年辛苦啦，谢谢你一直带着基米奈一起打怪升级，明年继续并肩前行 ♥",
                "倒数迎接新一年前，先来把今年的最后一次每日签到和摸摸头补齐吧喵！",
            ],
            "en": [
                "🥂 Happy New Year's Eve! Thanks for building and exploring together all year—onward to the next ♥",
                "Before the countdown hits zero, don't forget one last daily check-in and headpat!",
            ],
        },
    },
]

# ---------------------------------------------------------------------------
# 36 Bilingual Achievements (4 balanced categories, culturally neutral numbers)
# ---------------------------------------------------------------------------
ACHIEVEMENTS = [
    # Start & Check-in (8)
    {
        "id": "first_open", "cat": "start", "icon": "🚪",
        "name": {"zh-CN": "初见基米奈", "en": "First Encounter"},
        "desc": {"zh-CN": "首次启动现代桌面版 DSH 工具箱", "en": "Launch the desktop DSH Toolbox for the first time"},
    },
    {
        "id": "open_10", "cat": "start", "icon": "🏠",
        "name": {"zh-CN": "常驻桌面", "en": "Desktop Regular"},
        "desc": {"zh-CN": "累计打开工具箱达到 10 次，已是老熟人啦", "en": "Open DSH Toolbox 10 times in total"},
    },
    {
        "id": "checkin_1", "cat": "start", "icon": "📅",
        "name": {"zh-CN": "每日一签", "en": "First Check-In"},
        "desc": {"zh-CN": "完成首次每日签到并领取今日猫猫签运", "en": "Complete your first daily check-in and draw a fortune"},
    },
    {
        "id": "checkin_3", "cat": "start", "icon": "🔥",
        "name": {"zh-CN": "三日之约", "en": "Three-Day Pact"},
        "desc": {"zh-CN": "累计签到达到 3 天", "en": "Reach 3 total check-in days"},
    },
    {
        "id": "checkin_7", "cat": "start", "icon": "🌟",
        "name": {"zh-CN": "忠实伙伴", "en": "Faithful Companion"},
        "desc": {"zh-CN": "累计签到达到 7 天", "en": "Reach 7 total check-in days"},
    },
    {
        "id": "streak_7", "cat": "start", "icon": "🔗",
        "name": {"zh-CN": "七日连签", "en": "7-Day Streak"},
        "desc": {"zh-CN": "连续 7 天不间断来找猫猫打卡签到", "en": "Check in for 7 consecutive days without breaking the streak"},
    },
    {
        "id": "checkin_30", "cat": "start", "icon": "👑",
        "name": {"zh-CN": "铁杆同行者", "en": "Devoted Voyager"},
        "desc": {"zh-CN": "累计签到达到 30 天", "en": "Reach 30 total check-in days"},
    },
    {
        "id": "top_fortune", "cat": "start", "icon": "🎋",
        "name": {"zh-CN": "天选上上签", "en": "Mythic Fortune"},
        "desc": {"zh-CN": "每日签到抽到隐藏的「上上签」特批运势", "en": "Draw the rare 'Supreme Luck' fortune on daily check-in"},
    },
    # Ops & Maintenance (12)
    {
        "id": "task_ok_1", "cat": "ops", "icon": "⚡",
        "name": {"zh-CN": "小试牛刀", "en": "First Run"},
        "desc": {"zh-CN": "首次在工具箱中成功执行完一项任务", "en": "Successfully complete your first task in the toolbox"},
    },
    {
        "id": "task_ok_10", "cat": "ops", "icon": "🛠️",
        "name": {"zh-CN": "运维老手", "en": "Seasoned Maintainer"},
        "desc": {"zh-CN": "累计成功运行 10 次工具箱任务", "en": "Complete 10 toolbox tasks successfully"},
    },
    {
        "id": "task_ok_50", "cat": "ops", "icon": "🚀",
        "name": {"zh-CN": "自动化大师", "en": "Automation Master"},
        "desc": {"zh-CN": "累计成功运行 50 次工具箱任务", "en": "Complete 50 toolbox tasks successfully"},
    },
    {
        "id": "task_err_1", "cat": "ops", "icon": "🩹",
        "name": {"zh-CN": "踩坑纪念", "en": "Battle Scar"},
        "desc": {"zh-CN": "首次遇到任务报错或非零返回（别怕，有猫猫兜底！）", "en": "Encounter your first non-zero task exit (we've got your back!)"},
    },
    {
        "id": "health_100", "cat": "ops", "icon": "💚",
        "name": {"zh-CN": "满分强迫症", "en": "All-Green Perfection"},
        "desc": {"zh-CN": "工具箱健康审查拿到 100 分全绿状态", "en": "Achieve a perfect 100/100 health score"},
    },
    {
        "id": "full_health_1", "cat": "ops", "icon": "🩺",
        "name": {"zh-CN": "深度体检官", "en": "Health Inspector"},
        "desc": {"zh-CN": "完成至少 1 次一键全面深度体检", "en": "Run at least 1 full deep health check"},
    },
    {
        "id": "full_health_5", "cat": "ops", "icon": "🏥",
        "name": {"zh-CN": "体检常客", "en": "Preventive Care"},
        "desc": {"zh-CN": "累计完成 5 次全面深度体检，防患于未然", "en": "Run 5 full deep health checks"},
    },
    {
        "id": "theme_switch", "cat": "ops", "icon": "🌓",
        "name": {"zh-CN": "昼夜切换师", "en": "Day & Night"},
        "desc": {"zh-CN": "体验过深色与浅色双主题切换", "en": "Switch between Dark and Light themes"},
    },
    {
        "id": "github_explorer", "cat": "ops", "icon": "🐙",
        "name": {"zh-CN": "开源探索者", "en": "Open-Source Explorer"},
        "desc": {"zh-CN": "在插件管理中一键直达打开插件的 GitHub 仓库主页", "en": "Open a plugin's GitHub repository directly from the manager"},
    },
    {
        "id": "source_diver", "cat": "ops", "icon": "📁",
        "name": {"zh-CN": "源码考古家", "en": "Folder Diver"},
        "desc": {"zh-CN": "在插件管理中一键直达打开插件本地目录", "en": "Open a plugin's local directory from the manager"},
    },
    {
        "id": "config_tuner", "cat": "ops", "icon": "🎛️",
        "name": {"zh-CN": "配置调校师", "en": "Config Tuner"},
        "desc": {"zh-CN": "通过可视化弹窗调整过忽略列表等插件配置", "en": "Customize plugin settings (e.g. ignore list) via the visual dialog"},
    },
    {
        "id": "log_reader", "cat": "ops", "icon": "📜",
        "name": {"zh-CN": "排障侦探", "en": "Log Detective"},
        "desc": {"zh-CN": "在「工具与日志」里翻阅过运行日志", "en": "Inspect runtime logs in the Tools & Logs tab"},
    },
    # Headpats & Mascot (10)
    {
        "id": "pat_10", "cat": "pat", "icon": "🐾",
        "name": {"zh-CN": "初尝肉垫", "en": "First Headpats"},
        "desc": {"zh-CN": "摸摸头计数达到 10 次", "en": "Reach 10 headpats"},
    },
    {
        "id": "pat_100", "cat": "pat", "icon": "💗",
        "name": {"zh-CN": "百摸成瘾", "en": "Centurion Patter"},
        "desc": {"zh-CN": "摸摸头计数达到 100 次", "en": "Reach 100 headpats"},
    },
    {
        "id": "pat_500", "cat": "pat", "icon": "💞",
        "name": {"zh-CN": "粘人小猫", "en": "Clingy Kitty"},
        "desc": {"zh-CN": "摸摸头计数达到 500 次，解锁 Lv.4 深度粘人期", "en": "Reach 500 headpats and unlock Affection Lv.4"},
    },
    {
        "id": "pat_777", "cat": "pat", "icon": "✨",
        "name": {"zh-CN": "幸运七七七", "en": "Lucky 777"},
        "desc": {"zh-CN": "摸摸头计数触达 777 次幸运星光里程碑", "en": "Hit the lucky 777 headpat milestone"},
    },
    {
        "id": "pat_1000", "cat": "pat", "icon": "🏆",
        "name": {"zh-CN": "千次撸猫传说", "en": "Legendary 1,000"},
        "desc": {"zh-CN": "摸摸头计数触达 1000 次，晋升满级灵魂伴侣", "en": "Reach 1,000 headpats and unlock max Affection Lv.5"},
    },
    {
        "id": "beg_kitty", "cat": "pat", "icon": "🥺",
        "name": {"zh-CN": "求求猫猫啦", "en": "Pretty Please"},
        "desc": {"zh-CN": "首次向基米奈乞求减少摸头次数", "en": "Ask Jiminai to roll back your headpat counter once"},
    },
    {
        "id": "beg_master", "cat": "pat", "icon": "🎭",
        "name": {"zh-CN": "撒娇惯犯", "en": "Serial Pleader"},
        "desc": {"zh-CN": "累计向基米奈乞求减次数达到 5 次", "en": "Ask Jiminai to roll back the counter 5 times"},
    },
    {
        "id": "pat_reset", "cat": "pat", "icon": "🔄",
        "name": {"zh-CN": "时光倒流", "en": "Turn Back Time"},
        "desc": {"zh-CN": "重置过一次摸头计数，从零开始重新养成", "en": "Reset the headpat counter to 0 and start the bond anew"},
    },
    {
        "id": "affection_switch", "cat": "pat", "icon": "🎚️",
        "name": {"zh-CN": "性格收藏家", "en": "Mood Collector"},
        "desc": {"zh-CN": "满级解锁后自由切换体验过基米奈的不同好感挡位", "en": "Switch between unlocked Affection tiers after reaching Lv.5"},
    },
    {
        "id": "quiet_pat", "cat": "pat", "icon": "🤫",
        "name": {"zh-CN": "静音偷摸", "en": "Stealth Pat"},
        "desc": {"zh-CN": "关掉摸头音效后悄悄摸过基米奈的头", "en": "Sneak a headpat while sound effects are muted"},
    },
    # Secrets & Holidays (6)
    {
        "id": "egg_modal", "cat": "secret", "icon": "✦",
        "name": {"zh-CN": "发现秘密印记", "en": "Secret Signature"},
        "desc": {"zh-CN": "点开隐藏在角落里的「基米奈的专属印记」", "en": "Open Jiminai's hidden signature card in the corner"},
    },
    {
        "id": "festival_egg", "cat": "secret", "icon": "🎊",
        "name": {"zh-CN": "节日奇遇", "en": "Holiday Surprise"},
        "desc": {"zh-CN": "在任意节日当天触发基米奈节日限定彩蛋", "en": "Trigger a holiday-exclusive easter egg on a special date"},
    },
    {
        "id": "festival_3", "cat": "secret", "icon": "🏮",
        "name": {"zh-CN": "四季同行", "en": "Through the Seasons"},
        "desc": {"zh-CN": "累计收集 3 个不同节日的基米奈限定彩蛋", "en": "Collect holiday easter eggs from 3 different holidays"},
    },
    {
        "id": "night_owl", "cat": "secret", "icon": "🌙", "hidden": True,
        "name": {"zh-CN": "深夜修仙党", "en": "Midnight Owl"},
        "desc": {"zh-CN": "在凌晨 00:00–05:00 打开工具箱干活（记得早睡喵！）", "en": "Open the toolbox between 00:00 and 05:00 (get some sleep!)"},
    },
    {
        "id": "early_bird", "cat": "secret", "icon": "🌅", "hidden": True,
        "name": {"zh-CN": "晨光早起鸟", "en": "Early Bird"},
        "desc": {"zh-CN": "在清晨 05:00–08:00 就打开工具箱开工（超自律喵！）", "en": "Open the toolbox between 05:00 and 08:00—so productive!"},
    },
    {
        "id": "zero_beg", "cat": "secret", "icon": "🫙", "hidden": True,
        "name": {"zh-CN": "倒欠猫猫头", "en": "Negative Pats?!"},
        "desc": {"zh-CN": "摸头计数已经是 0 时还继续点「乞求减次数」逗猫", "en": "Ask to subtract pats when the counter is already at 0"},
    },
]

_ACH_BY_ID = {a["id"]: a for a in ACHIEVEMENTS}

_FORTUNES = [
    (
        {"zh-CN": "大吉", "en": "Great Luck"},
        {
            "zh-CN": "插件秒更零冲突，体检一路全绿，今天做什么都顺手喵！",
            "en": "Clean updates, zero conflicts, all-green checks—everything flows smoothly today!",
        },
    ),
    (
        {"zh-CN": "大吉", "en": "Great Luck"},
        {
            "zh-CN": "异色瞳星光满格：宜折腾新插件、宜写代码，忌熬夜！",
            "en": "Starlight meter maxed out: great day to explore new plugins and code—just don't stay up late!",
        },
    ),
    (
        {"zh-CN": "中吉", "en": "Good Luck"},
        {
            "zh-CN": "风平浪静全绿日，摸三下基米奈还能额外叠加好运 buff~",
            "en": "A calm, all-green day—three extra headpats grant bonus luck buff~",
        },
    ),
    (
        {"zh-CN": "中吉", "en": "Good Luck"},
        {
            "zh-CN": "今日适合给工具箱跑一次一键体检，把小隐患全赶跑！",
            "en": "A great day to run a one-click health check and sweep away tiny glitches!",
        },
    ),
    (
        {"zh-CN": "小吉", "en": "Mild Luck"},
        {
            "zh-CN": "稳稳当当不翻车，遇到报错别慌，急救中心随时罩着你。",
            "en": "Steady and reliable—if anything hiccups, the Rescue Center has your back.",
        },
    ),
    (
        {"zh-CN": "上上签", "en": "Supreme Luck"},
        {
            "zh-CN": "猫猫特批隐藏签！今日灵感爆棚、编译一遍过、零 431 报错 ✦",
            "en": "Rare hidden fortune! Peak inspiration, first-try builds, and zero 431 errors ✦",
        },
    ),
]

_BEG_REPLIES = {
    "zh-CN": [
        "唔……求我干嘛啦！好吧好吧，看在你眼巴巴的份上，偷偷帮你擦掉 {d} 下喵！",
        "哼，按超了才来撒娇求猫猫吗？勉为其难把计数器往回调 {d} 下，下次慢点按啦！",
        "喵呜……真是拿你没办法呢，爪子一挥帮你减掉 {d} 次，快去卡你想看的彩蛋数字吧 ✨",
        "就这一次哦……才不是心软呢！已乖乖减去 {d} 次，记得多夸本喵两句！(///>_<///)",
        "叮！时光倒流魔法生效，悄悄退回 {d} 下——这次一定要看清里程碑礼花哦~",
    ],
    "en": [
        "Hmph... fine, since you asked so nicely, I secretly rolled back {d} pat(s)!",
        "Overshot your favorite number again? I dialed it back by {d}—tap slower next time!",
        "Meow... can't say no to you. One paw wave and {d} pat(s) are gone—go catch that milestone ✨",
        "Just this once! I-I'm not going soft! Subtracted {d} pat(s), now praise me! (///>_<///)",
        "Ding! Time-rewind magic worked: -{d} pat(s). Don't miss the fireworks this time~",
    ],
}


def _norm_lang(lang):
    return "en" if str(lang or "").lower().startswith("en") else "zh-CN"


def _t(val, lang):
    if isinstance(val, dict):
        lk = _norm_lang(lang)
        return val.get(lk) or val.get("zh-CN") or ""
    return str(val or "")


def _today_str(now_dt=None):
    dt = now_dt or datetime.datetime.now()
    return dt.strftime("%Y-%m-%d")


def _visible_festivals(lang="zh-CN"):
    lk = _norm_lang(lang)
    if lk == "en":
        return [f for f in FESTIVALS if f.get("scope") == "global"]
    return list(FESTIVALS)


def get_active_festivals(now_dt=None, lang="zh-CN"):
    """Return all holidays matching today for the selected language."""
    dt = now_dt or datetime.datetime.now()
    ymd = dt.strftime("%Y-%m-%d")
    mmdd = dt.strftime("%m-%d")
    hits = []
    for f in _visible_festivals(lang):
        if mmdd in (f.get("mmdd") or ()) or ymd in (f.get("exact") or ()):
            hits.append(f)
    return hits


def get_today_fortune(today_str=None, lang="zh-CN"):
    ds = today_str or _today_str()
    h = int(hashlib.md5(("jiminai-fortune-" + ds).encode("utf-8")).hexdigest()[:8], 16)
    grade_map, text_map = _FORTUNES[h % len(_FORTUNES)]
    is_top = (h % len(_FORTUNES)) == (len(_FORTUNES) - 1)
    return {
        "date": ds,
        "grade": _t(grade_map, lang),
        "text": _t(text_map, lang),
        "isTop": is_top,
    }


def _calc_streak(days_sorted):
    if not days_sorted:
        return 0
    seen = set(days_sorted)
    today = datetime.date.today()
    cur = today if today.isoformat() in seen else (today - datetime.timedelta(days=1))
    streak = 0
    while cur.isoformat() in seen:
        streak += 1
        cur -= datetime.timedelta(days=1)
    return streak


def _calc_max_streak(days_sorted):
    if not days_sorted:
        return 0
    best = 0
    cur = 0
    prev = None
    for s in days_sorted:
        try:
            d = datetime.date.fromisoformat(s)
        except Exception:
            continue
        if prev is not None and (d - prev).days == 1:
            cur += 1
        elif prev != d:
            cur = 1
        if cur > best:
            best = cur
        prev = d
    return best


def normalize_fun(raw, current_pats=0):
    f = dict(raw) if isinstance(raw, dict) else {}
    now_iso = time.strftime("%Y-%m-%d %H:%M:%S")
    f.setdefault("firstOpenIso", now_iso)
    f["openCount"] = int(f.get("openCount") or 0)
    days = sorted(set(str(x) for x in (f.get("checkinDays") or []) if x))
    f["checkinDays"] = days[-400:]
    f["checkinTotal"] = max(int(f.get("checkinTotal") or 0), len(f["checkinDays"]))
    f["maxStreak"] = max(int(f.get("maxStreak") or 0), _calc_max_streak(f["checkinDays"]))
    f["gotTopFortune"] = bool(f.get("gotTopFortune"))
    f["taskOk"] = int(f.get("taskOk") or 0)
    f["taskErr"] = int(f.get("taskErr") or 0)
    f["healthChecks"] = int(f.get("healthChecks") or 0)
    f["perfectHealth"] = bool(f.get("perfectHealth"))
    f["themeSwitches"] = int(f.get("themeSwitches") or 0)
    f["githubOpens"] = int(f.get("githubOpens") or 0)
    f["dirOpens"] = int(f.get("dirOpens") or 0)
    f["configEdits"] = int(f.get("configEdits") or 0)
    f["logReads"] = int(f.get("logReads") or 0)
    f["begCount"] = int(f.get("begCount") or 0)
    f["zeroBeg"] = bool(f.get("zeroBeg"))
    f["patResets"] = int(f.get("patResets") or 0)
    f["eggOpens"] = int(f.get("eggOpens") or 0)
    f["quietPat"] = bool(f.get("quietPat"))
    f["affectionSwitched"] = bool(f.get("affectionSwitched"))
    f["maxPats"] = max(int(f.get("maxPats") or 0), int(current_pats or 0))
    ov = int(f.get("affectionOverride") or 0)
    f["affectionOverride"] = ov if 0 <= ov <= 5 else 0
    f["festivalsSeen"] = sorted(set(str(x) for x in (f.get("festivalsSeen") or []) if x))
    f["unlocked"] = dict(f.get("unlocked") or {})
    return f


def evaluate_achievements(fun, current_pats=0, now_dt=None, lang="zh-CN"):
    """Evaluate achievement rules and return newly unlocked localized entries."""
    dt = now_dt or datetime.datetime.now()
    ts = dt.strftime("%Y-%m-%d %H:%M")
    lk = _norm_lang(lang)
    unlocked = fun["unlocked"]
    newly = []

    def _unlock(aid):
        if aid not in unlocked and aid in _ACH_BY_ID:
            unlocked[aid] = ts
            a = _ACH_BY_ID[aid]
            newly.append({
                "id": a["id"],
                "icon": a["icon"],
                "name": _t(a["name"], lk),
                "desc": _t(a["desc"], lk),
            })

    pats = max(int(current_pats or 0), int(fun.get("maxPats") or 0))
    fun["maxPats"] = pats

    # Record active holiday(s) for current locale
    active_fests = get_active_festivals(dt, lang=lk)
    if active_fests:
        seen = set(fun.get("festivalsSeen") or [])
        for af in active_fests:
            seen.add(af["id"])
        fun["festivalsSeen"] = sorted(seen)

    days = fun.get("checkinDays") or []
    ms = max(int(fun.get("maxStreak") or 0), _calc_max_streak(days))
    fun["maxStreak"] = ms
    if not fun.get("gotTopFortune"):
        for d in days:
            if get_today_fortune(d, lang=lk).get("isTop"):
                fun["gotTopFortune"] = True
                break

    if fun.get("openCount", 0) >= 1:
        _unlock("first_open")
    if fun.get("openCount", 0) >= 10:
        _unlock("open_10")
    if 0 <= dt.hour < 5 and fun.get("openCount", 0) >= 1:
        _unlock("night_owl")
    if 5 <= dt.hour < 8 and fun.get("openCount", 0) >= 1:
        _unlock("early_bird")

    ct = max(int(fun.get("checkinTotal") or 0), len(days))
    if ct >= 1:
        _unlock("checkin_1")
    if ct >= 3:
        _unlock("checkin_3")
    if ct >= 7:
        _unlock("checkin_7")
    if ms >= 7:
        _unlock("streak_7")
    if ct >= 30:
        _unlock("checkin_30")
    if fun.get("gotTopFortune"):
        _unlock("top_fortune")

    if fun.get("taskOk", 0) >= 1:
        _unlock("task_ok_1")
    if fun.get("taskOk", 0) >= 10:
        _unlock("task_ok_10")
    if fun.get("taskOk", 0) >= 50:
        _unlock("task_ok_50")
    if fun.get("taskErr", 0) >= 1:
        _unlock("task_err_1")
    if fun.get("perfectHealth"):
        _unlock("health_100")
    if fun.get("healthChecks", 0) >= 1:
        _unlock("full_health_1")
    if fun.get("healthChecks", 0) >= 5:
        _unlock("full_health_5")
    if fun.get("themeSwitches", 0) >= 1:
        _unlock("theme_switch")
    if fun.get("githubOpens", 0) >= 1:
        _unlock("github_explorer")
    if fun.get("dirOpens", 0) >= 1:
        _unlock("source_diver")
    if fun.get("configEdits", 0) >= 1:
        _unlock("config_tuner")
    if fun.get("logReads", 0) >= 1:
        _unlock("log_reader")

    if pats >= 10:
        _unlock("pat_10")
    if pats >= 100:
        _unlock("pat_100")
    if pats >= 500:
        _unlock("pat_500")
    if pats >= 777:
        _unlock("pat_777")
    if pats >= 1000:
        _unlock("pat_1000")
    if fun.get("begCount", 0) >= 1:
        _unlock("beg_kitty")
    if fun.get("begCount", 0) >= 5:
        _unlock("beg_master")
    if fun.get("zeroBeg"):
        _unlock("zero_beg")
    if fun.get("patResets", 0) >= 1:
        _unlock("pat_reset")
    if fun.get("affectionSwitched") or int(fun.get("affectionOverride") or 0) > 0:
        _unlock("affection_switch")
    if fun.get("quietPat"):
        _unlock("quiet_pat")

    if fun.get("eggOpens", 0) >= 1:
        _unlock("egg_modal")
    if fun.get("festivalsSeen"):
        _unlock("festival_egg")
    if len(fun.get("festivalsSeen") or []) >= 3:
        _unlock("festival_3")

    return newly


def pick_beg_reply(beg_count, deducted, lang="zh-CN"):
    lk = _norm_lang(lang)
    pool = _BEG_REPLIES.get(lk) or _BEG_REPLIES["zh-CN"]
    tpl = pool[int(beg_count) % len(pool)]
    return tpl.format(d=deducted)


def build_fun_payload(fun, current_pats=0, now_dt=None, lang="zh-CN"):
    """Build localized payload for the Achievement Hall & Holiday Collection."""
    dt = now_dt or datetime.datetime.now()
    lk = _norm_lang(lang)
    today = _today_str(dt)
    vis_fests = _visible_festivals(lk)
    active = get_active_festivals(dt, lang=lk)
    active_ids = {f["id"] for f in active}
    seen_fests = set(fun.get("festivalsSeen") or [])
    unlocked = fun.get("unlocked") or {}

    hidden_name = "???" if lk == "en" else "？？？"
    hidden_desc = (
        "Hidden achievement — unlocks automatically once secret conditions are met"
        if lk == "en"
        else "隐藏成就，满足神秘条件后自动解锁"
    )

    ach_list = []
    for a in ACHIEVEMENTS:
        aid = a["id"]
        is_un = aid in unlocked
        ach_list.append({
            "id": aid,
            "cat": a["cat"],
            "icon": a["icon"],
            "name": _t(a["name"], lk) if (is_un or not a.get("hidden")) else hidden_name,
            "desc": _t(a["desc"], lk) if (is_un or not a.get("hidden")) else hidden_desc,
            "hidden": bool(a.get("hidden")),
            "unlocked": is_un,
            "unlockedAt": unlocked.get(aid) or "",
        })

    fest_list = []
    for f in vis_fests:
        fid = f["id"]
        is_today = fid in active_ids
        is_seen = (fid in seen_fests) or is_today
        fest_list.append({
            "id": fid,
            "icon": f["icon"],
            "name": _t(f["name"], lk),
            "dateHint": _t(f["dateHint"], lk),
            "isToday": is_today,
            "collected": is_seen,
            "quotes": (f["quotes"].get(lk) or f["quotes"].get("zh-CN") or []) if is_seen else [],
        })

    days = fun.get("checkinDays") or []
    checked_today = today in days
    streak = _calc_streak(days)

    return {
        "lang": lk,
        "today": today,
        "checkedInToday": checked_today,
        "checkinTotal": max(int(fun.get("checkinTotal") or 0), len(days)),
        "checkinStreak": streak,
        "fortune": get_today_fortune(today, lang=lk),
        "activeFestivals": [
            {
                "id": f["id"],
                "icon": f["icon"],
                "name": _t(f["name"], lk),
                "quotes": f["quotes"].get(lk) or f["quotes"].get("zh-CN") or [],
            }
            for f in active
        ],
        "festivals": fest_list,
        "festivalsCollected": sum(1 for x in fest_list if x["collected"]),
        "festivalsTotal": len(fest_list),
        "achievements": ach_list,
        "unlockedCount": sum(1 for x in ach_list if x["unlocked"]),
        "totalCount": len(ach_list),
        "stats": {
            "firstOpenIso": fun.get("firstOpenIso") or "",
            "openCount": int(fun.get("openCount") or 0),
            "taskOk": int(fun.get("taskOk") or 0),
            "taskErr": int(fun.get("taskErr") or 0),
            "healthChecks": int(fun.get("healthChecks") or 0),
            "begCount": int(fun.get("begCount") or 0),
            "patResets": int(fun.get("patResets") or 0),
            "currentPats": int(current_pats or 0),
            "maxPats": max(int(fun.get("maxPats") or 0), int(current_pats or 0)),
            "affectionOverride": int(fun.get("affectionOverride") or 0),
        },
    }
