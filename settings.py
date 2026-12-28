# settings.py

# 数据库的过滤条件. 更改这个变量以适应不同的数据库. 

page_filters = {
    '状态': '完成',
    '类型': '电绘',
}

# 一个页面由很多的blocks构成, 这里只筛选类型为image的block. 不需要更改这个变量.

block_filters = {
    'type': 'image'
}

# 文件名使用的日期属性

date_property = '更新日期'

# 页面标题对应的tag名称. 默认就是Name, 所以如果没有在Notion中更改的话这里也不需要改. 

name_property = 'Name'

# 已存在的 OneDrive 文件夹，路径从本人网盘的根目录算起。

onedrive_outdir = '/SWAP/Commissions/'

# 日志的位置

onedrive_logname = 'workflow.log'
