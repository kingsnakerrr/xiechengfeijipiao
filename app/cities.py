"""
Common domestic & international airport/city codes for Ctrip flight queries.
"""

CITIES = [
    {"name": "北京", "code": "BJS", "pinyin": "beijing"},
    {"name": "上海", "code": "SHA", "pinyin": "shanghai"},
    {"name": "广州", "code": "CAN", "pinyin": "guangzhou"},
    {"name": "深圳", "code": "SZX", "pinyin": "shenzhen"},
    {"name": "成都", "code": "CTU", "pinyin": "chengdu"},
    {"name": "杭州", "code": "HGH", "pinyin": "hangzhou"},
    {"name": "重庆", "code": "CKG", "pinyin": "chongqing"},
    {"name": "西安", "code": "SIA", "pinyin": "xian"},
    {"name": "南京", "code": "NKG", "pinyin": "nanjing"},
    {"name": "武汉", "code": "WUH", "pinyin": "wuhan"},
    {"name": "厦门", "code": "XMN", "pinyin": "xiamen"},
    {"name": "青岛", "code": "TAO", "pinyin": "qingdao"},
    {"name": "三亚", "code": "SYX", "pinyin": "sanya"},
    {"name": "海口", "code": "HAK", "pinyin": "haikou"},
    {"name": "昆明", "code": "KMG", "pinyin": "kunming"},
    {"name": "长沙", "code": "CSX", "pinyin": "changsha"},
    {"name": "郑州", "code": "CGO", "pinyin": "zhengzhou"},
    {"name": "天津", "code": "TSN", "pinyin": "tianjin"},
    {"name": "大连", "code": "DLC", "pinyin": "dalian"},
    {"name": "沈阳", "code": "SHE", "pinyin": "shenyang"},
    {"name": "哈尔滨", "code": "HRB", "pinyin": "haerbin"},
    {"name": "福州", "code": "FOC", "pinyin": "fuzhou"},
    {"name": "济南", "code": "TNA", "pinyin": "jinan"},
    {"name": "贵阳", "code": "KWE", "pinyin": "guiyang"},
    {"name": "南宁", "code": "NNG", "pinyin": "nanning"},
    {"name": "乌鲁木齐", "code": "URC", "pinyin": "wulumuqi"},
    {"name": "拉萨", "code": "LXA", "pinyin": "lasa"},
    {"name": "珠海", "code": "ZUH", "pinyin": "zhuhai"},
    {"name": "宁波", "code": "NGB", "pinyin": "ningbo"},
    {"name": "无锡", "code": "WUX", "pinyin": "wuxi"},
    {"name": "合肥", "code": "HFE", "pinyin": "hefei"},
    {"name": "太原", "code": "TYN", "pinyin": "taiyuan"},
    {"name": "兰州", "code": "LHW", "pinyin": "lanzhou"},
    {"name": "长春", "code": "CGQ", "pinyin": "changchun"},
    {"name": "温州", "code": "WNZ", "pinyin": "wenzhou"},
    {"name": "香港", "code": "HKG", "pinyin": "xianggang"},
    {"name": "澳门", "code": "MFM", "pinyin": "aomen"},
    {"name": "台北", "code": "TPE", "pinyin": "taibei"},
    {"name": "东京", "code": "TYO", "pinyin": "dongjing"},
    {"name": "大阪", "code": "OSA", "pinyin": "daban"},
    {"name": "首尔", "code": "SEL", "pinyin": "shouer"},
    {"name": "曼谷", "code": "BKK", "pinyin": "mangu"},
    {"name": "新加坡", "code": "SIN", "pinyin": "xinjiapo"},
    {"name": "吉隆坡", "code": "KUL", "pinyin": "jilongpo"},
    {"name": "悉尼(澳大利亚)", "code": "SYD", "pinyin": "xini"},
    {"name": "墨尔本", "code": "MEL", "pinyin": "moerben"},
    {"name": "奥克兰", "code": "AKL", "pinyin": "aokelan"},
    {"name": "悉尼(加拿大)", "code": "YQY", "pinyin": "xinijianada"},
    {"name": "多伦多", "code": "YYZ", "pinyin": "duolunduo"},
    {"name": "温哥华", "code": "YVR", "pinyin": "wengehua"},
    {"name": "蒙特利尔", "code": "YUL", "pinyin": "mengtelier"},
    {"name": "哈利法克斯", "code": "YHZ", "pinyin": "halifakesi"},
    {"name": "卡尔加里", "code": "YYC", "pinyin": "kaerjiali"},
    {"name": "渥太华", "code": "YOW", "pinyin": "wotaihua"},
    {"name": "伦敦", "code": "LON", "pinyin": "lundun"},
    {"name": "巴黎", "code": "PAR", "pinyin": "bali"},
    {"name": "法兰克福", "code": "FRA", "pinyin": "falankefu"},
    {"name": "阿姆斯特丹", "code": "AMS", "pinyin": "amusitedan"},
    {"name": "纽约", "code": "NYC", "pinyin": "niuyue"},
    {"name": "洛杉矶", "code": "LAX", "pinyin": "luoshanji"},
    {"name": "旧金山", "code": "SFO", "pinyin": "jiujinshan"},
    {"name": "西雅图", "code": "SEA", "pinyin": "xiyatu"},
    {"name": "芝加哥", "code": "CHI", "pinyin": "zhijiage"},
    {"name": "迪拜", "code": "DXB", "pinyin": "dibai"},
    {"name": "多哈", "code": "DOH", "pinyin": "duoha"},
    {"name": "伊斯坦布尔", "code": "IST", "pinyin": "yisitanbuer"},
]

CITY_CODE_MAP = {c["code"].upper(): c["name"] for c in CITIES}


def resolve_city_name(code: str, fallback: str = "") -> str:
    code_up = (code or "").strip().upper()
    if code_up in CITY_CODE_MAP:
        return CITY_CODE_MAP[code_up]
    if fallback and fallback.strip().upper() != code_up:
        return fallback.strip()
    return code_up
