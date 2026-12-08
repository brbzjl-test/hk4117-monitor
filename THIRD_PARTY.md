# 协议资料来源

本项目的 Python 代码为独立实现，没有复制无许可证仓库的源代码。

设备命令、数据布局和实机验证事实参考：

- [vilicvane/hik-tb4117](https://github.com/vilicvane/hik-tb4117)：TB-4117-3/S 的 HCUSB UVC 协议逆向资料，特别是 2046 辐射抓拍、`120×160 f32 °C` 矩阵、2044/2045 人体补偿以及 UVC 流协商。
- [lxydiy/LiThermal](https://github.com/lxydiy/LiThermal)：TB4117 硬件和部署经验（GPL-3.0；本项目未复制其代码）。
- [delphicchen/MAG160_ThermalCam](https://github.com/delphicchen/MAG160_ThermalCam)：TB-4117 新固件的 2039 coding type 2、FRMI 温度流布局与实机帧率研究（非商业许可证；本项目依据协议事实独立实现）。

协议事实和接口兼容性不构成对上述项目源代码的再分发。相关作者与贡献者的逆向和实机验证工作应获得充分署名。
