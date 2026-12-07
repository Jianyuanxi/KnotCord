"""问到以前的事时走混合检索（12-07）。"""
from knotcord import recall


def test_has_cue():
    yes = ["之前那个招行的我问过你", "上次那个 bug 怎么修的", "你还记得题目吗", "我们讨论过这个方案",
           "前面遇到新建不了笔记的问题", "你记录的那个分数"]
    no = ["帮我写个脚本", "继续优化吧", "宝塔面板", "这个页面按钮偏了"]
    assert all(recall.has_cue(s) for s in yes)
    assert not any(recall.has_cue(s) for s in no)
