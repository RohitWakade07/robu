"""Launch UNO Q mapping or localization with optional waypoint execution."""
from pathlib import Path

from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument, IncludeLaunchDescription, SetLaunchConfiguration
from launch.conditions import IfCondition, UnlessCondition
from launch.launch_description_sources import PythonLaunchDescriptionSource
from launch.substitutions import LaunchConfiguration, PythonExpression
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterFile, ParameterValue
from nav2_common.launch import RewrittenYaml


def generate_launch_description():
    share = Path(get_package_share_directory('armsbot_navigation'))
    nav2 = Path(get_package_share_directory('nav2_bringup'))
    slam = Path(get_package_share_directory('slam_toolbox'))
    mode = LaunchConfiguration('mode')
    host = LaunchConfiguration('host')
    navigation = LaunchConfiguration('navigation')
    full_navigation = PythonExpression(["'", navigation, "' != 'preview'"])
    mapping_motion = [
        "'", navigation, "' == 'preview' and '", mode, "' == 'slam' and '",
        LaunchConfiguration('mapping_teleop'), "' == 'true'",
    ]
    guard_enabled = PythonExpression(["'", navigation, "' != 'preview' or (", *mapping_motion, ")"])
    nav_velocity = '/uno_q/nav_cmd_vel'
    guarded_velocity = '/uno_q/guarded_cmd_vel'
    motion_enabled = ParameterValue(PythonExpression([
        "'", navigation, "' == 'execute' or (", *mapping_motion, ")",
    ]), value_type=bool)
    nav_allowed = ParameterValue(full_navigation, value_type=bool)
    params = RewrittenYaml(
        source_file=str(share / 'config/nav2_params.yaml'),
        root_key='',
        param_rewrites={
            'use_sim_time': 'false', 'set_initial_pose': 'false', 'allow_unknown': 'false',
            'planner_server.ros__parameters.GridBased.tolerance': '0.10',
        },
        convert_types=True,
    )
    waypoint_params = str(share / 'config/uno_q_waypoints.yaml')
    geometry = ParameterFile(str(share / 'config/uno_q_geometry.yaml'), allow_substs=True)
    navigator_trees = {
        'default_nav_to_pose_bt_xml': str(share / 'config/uno_q_follow_path.xml'),
        'default_nav_through_poses_bt_xml': str(share / 'config/uno_q_follow_through.xml'),
    }
    extra_nav_nodes = [
        ('nav2_controller', 'controller_server', 'controller_server'),
        ('nav2_behaviors', 'behavior_server', 'behavior_server'),
        ('nav2_bt_navigator', 'bt_navigator', 'bt_navigator'),
        ('nav2_waypoint_follower', 'waypoint_follower', 'waypoint_follower'),
    ]

    return LaunchDescription([
        DeclareLaunchArgument('mode', default_value='slam', choices=['slam', 'amcl']),
        DeclareLaunchArgument('navigation', default_value='preview',
                              choices=['preview', 'dry_run', 'execute']),
        DeclareLaunchArgument('host', default_value='192.168.29.249'),
        DeclareLaunchArgument('map', default_value=str(share / 'maps/my_map.yaml')),
        DeclareLaunchArgument('wheel_radius', default_value='0.1'),
        DeclareLaunchArgument('left_sign', default_value='1.0'),
        DeclareLaunchArgument('right_sign', default_value='1.0'),
        DeclareLaunchArgument('gyro_sign', default_value='-1.0'),
        DeclareLaunchArgument('gyro_scale', default_value='0.5'),
        DeclareLaunchArgument('drive_feedforward', default_value='1.0'),
        DeclareLaunchArgument('mapping_teleop', default_value='false', choices=['true', 'false']),
        DeclareLaunchArgument('remote_gui', default_value='false', choices=['true', 'false']),
        DeclareLaunchArgument('laser_x', default_value='0.20'),
        DeclareLaunchArgument('laser_y', default_value='0.0'),
        DeclareLaunchArgument('laser_yaw', default_value='0.0'),
        DeclareLaunchArgument('robot_front', default_value='0.25'),
        DeclareLaunchArgument('robot_rear', default_value='0.25'),
        DeclareLaunchArgument('robot_half_width', default_value='0.225'),
        DeclareLaunchArgument('web_bridge', default_value='true'),
        DeclareLaunchArgument('web_bind', default_value='127.0.0.1'),
        SetLaunchConfiguration('stop_front', PythonExpression([LaunchConfiguration('robot_front'), ' + 0.12'])),
        SetLaunchConfiguration('stop_rear', PythonExpression([LaunchConfiguration('robot_rear'), ' + 0.07'])),
        SetLaunchConfiguration('stop_half_width',
                               PythonExpression([LaunchConfiguration('robot_half_width'), ' + 0.07'])),
        Node(
            package='aamros', executable='uno_q_controller', output='screen',
            parameters=[{
                'host': host, 'publish_odom': True,
                'motion_enabled': motion_enabled, 'require_scan': True,
                'max_turn_rate': 1.0, 'max_wheel_command': 0.28,
                'left_feedforward': ParameterValue(
                    LaunchConfiguration('drive_feedforward'), value_type=float),
                'right_feedforward': ParameterValue(
                    LaunchConfiguration('drive_feedforward'), value_type=float),
                'encoder_heading_weight': 0.0, **{
                name: ParameterValue(LaunchConfiguration(name), value_type=float)
                for name in ('wheel_radius', 'left_sign', 'right_sign', 'gyro_sign', 'gyro_scale')
            }}],
            remappings=[('/cmd_vel', guarded_velocity)],
        ),
        Node(package='aamros', executable='uno_q_scan', output='screen',
             parameters=[{'host': host, **{
                 name: ParameterValue(LaunchConfiguration(name), value_type=float)
                 for name in ('laser_x', 'laser_y', 'laser_yaw',
                              'robot_front', 'robot_rear', 'robot_half_width')
             }}]),
        Node(package='aamros', executable='uno_q_command_mux', output='screen',
             condition=IfCondition(guard_enabled),
             parameters=[{'manual_allowed': motion_enabled, 'nav_allowed': nav_allowed}]),
        Node(package='aamros', executable='uno_q_remote', arguments=['--mapping'],
             output='screen', condition=IfCondition(LaunchConfiguration('remote_gui'))),
        Node(package='tf2_ros', executable='static_transform_publisher',
             arguments=['--x', LaunchConfiguration('laser_x'),
                        '--y', LaunchConfiguration('laser_y'),
                        '--yaw', LaunchConfiguration('laser_yaw'),
                        '--frame-id', 'base_link', '--child-frame-id', 'laser_frame']),
        IncludeLaunchDescription(
            PythonLaunchDescriptionSource(str(slam / 'launch/online_async_launch.py')),
            condition=IfCondition(PythonExpression(["'", mode, "' == 'slam'"])),
            launch_arguments={'use_sim_time': 'false',
                              'slam_params_file': str(share / 'config/uno_q_slam.yaml')}.items(),
        ),
        IncludeLaunchDescription(
            PythonLaunchDescriptionSource(str(nav2 / 'launch/localization_launch.py')),
            condition=IfCondition(PythonExpression(["'", mode, "' == 'amcl'"])),
            launch_arguments={'map': LaunchConfiguration('map'),
                              'params_file': params, 'use_sim_time': 'false'}.items(),
        ),
        Node(package='nav2_planner', executable='planner_server',
             name='planner_server', output='screen', parameters=[params, geometry]),
        Node(package='nav2_lifecycle_manager', executable='lifecycle_manager',
             name='lifecycle_manager_planner', output='screen',
             condition=UnlessCondition(full_navigation),
             parameters=[{'autostart': True, 'node_names': ['planner_server']}]),
        *[
            Node(package=package, executable=executable, name=name, output='screen',
                 condition=IfCondition(full_navigation),
                 parameters=[params, waypoint_params, geometry] + (
                     [navigator_trees] if name == 'bt_navigator' else []),
                 remappings=[('/cmd_vel', nav_velocity)])
            for package, executable, name in extra_nav_nodes
        ],
        Node(package='nav2_collision_monitor', executable='collision_monitor',
             name='collision_monitor', output='screen', condition=IfCondition(guard_enabled),
             parameters=[geometry]),
        Node(package='nav2_lifecycle_manager', executable='lifecycle_manager',
             name='lifecycle_manager_collision_monitor', output='screen',
             condition=IfCondition(guard_enabled),
             parameters=[{'autostart': True, 'node_names': ['collision_monitor']}]),
        Node(package='nav2_lifecycle_manager', executable='lifecycle_manager',
             name='lifecycle_manager_navigation', output='screen',
             condition=IfCondition(full_navigation),
             parameters=[{'autostart': True, 'node_names': [
                 'planner_server', *(name for _, _, name in extra_nav_nodes),
             ]}]),
        Node(package='armsbot_navigation', executable='wms_bridge', output='screen',
             condition=IfCondition(LaunchConfiguration('web_bridge')),
             additional_env={'WMS_MAP_MODE': mode, 'WMS_BRIDGE_BIND': LaunchConfiguration('web_bind')}),
    ])
