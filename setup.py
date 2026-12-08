# coding=utf-8
import setuptools

########################################################################################################################

plugin_identifier = "printarchive"
plugin_package = "octoprint_%s" % plugin_identifier
plugin_name = "OctoPrint-PrintArchive"
plugin_version = "0.1.0"
plugin_description = "Keeps a record of every print with its thumbnail, result, time, filament, webcam picture and notes"
plugin_author = "Nate Henjes"
plugin_author_email = "opensource.backlit538@slmail.me"
plugin_url = "https://github.com/nhenjes/OctoPrint-PrintArchive"
plugin_license = "AGPLv3"
plugin_additional_data = []

########################################################################################################################

def package_data_dirs(source, sub_folders):
	import os
	dirs = []

	for d in sub_folders:
		folder = os.path.join(source, d)
		if not os.path.exists(folder):
			continue

		for dirname, _, files in os.walk(folder):
			dirname = os.path.relpath(dirname, source)
			for f in files:
				dirs.append(os.path.join(dirname, f))

	return dirs

def params():
	name = plugin_name
	version = plugin_version
	description = plugin_description
	author = plugin_author
	author_email = plugin_author_email
	url = plugin_url
	license = plugin_license

	packages = [plugin_package]

	package_data = {plugin_package: package_data_dirs(plugin_package, ['static', 'templates', 'translations'] + plugin_additional_data)}
	include_package_data = True

	zip_safe = False

	install_requires = [r for r in open("requirements.txt").read().split("\n") if r.strip()]

	python_requires = ">=3.7,<4"

	entry_points = {
		"octoprint.plugin": ["%s = %s" % (plugin_identifier, plugin_package)]
	}

	return locals()

setuptools.setup(**params())
