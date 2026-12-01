"""Setup for grapl."""

from glob import glob

from setuptools import find_packages, setup

package_name = "grapl"

setup(
    name=package_name,
    version="0.1.0",
    packages=find_packages(exclude=["test"]),
    package_data={
        package_name: ["schema/*.yaml", "templates/*/*.j2", "web/*"],
    },
    data_files=[
        ("share/ament_index/resource_index/packages", ["resource/" + package_name]),
        ("share/" + package_name, ["package.xml", "README.md", "LICENSE"]),
        ("share/" + package_name + "/examples", glob("examples/*.yaml")),
    ],
    install_requires=["setuptools"],
    zip_safe=False,
    maintainer="Matthew Shields",
    maintainer_email="matthew.shields.1986@gmail.com",
    description="Whole-graph NoDL tooling: observe, describe, conform, diff, generate, edit.",
    license="MIT",
    entry_points={
        "console_scripts": [
            "grapl = grapl.cli:main",
        ],
        "ros2cli.command": [
            "grapl = grapl.command.grapl:GraplCommand",
        ],
    },
)
