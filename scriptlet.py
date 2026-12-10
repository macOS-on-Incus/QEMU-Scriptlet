# Some devices don’t make a lot of sense in the macOS world, at least for now
DELETED_DEVICES = {
  'device': ['qemu_gpu', 'qemu_keyboard', 'qemu_pcie8', 'qemu_pcie9', 'qemu_pcie10', 'qemu_pcie11',
             'qemu_pcie12', 'qemu_spice-usb1', 'qemu_spice-usb2', 'qemu_spice-usb3', 'qemu_tablet',
             'qemu_usb']
}

# Some need to be patched
PATCHED_DEVICES = {
  'device': {
    'dev-qemu_serial': {'bus': 'pcie.0', 'addr': None}
  }
}

# And a few need to be added
ADDED_DEVICES = {
  'audiodev': {
    'snd0': {'driver': 'spice'}
  },
  'device': {
    'apple_smc': {'driver': 'isa-applesmc',
                  'osk': 'ourhardworkbythesewordsguardedpleasedontsteal(c)AppleComputerInc'},
    'qemu_audio': {'driver': 'virtio-sound-pci', 'audiodev': 'snd0'},
    'qemu_sata': {'driver': 'ich9-ahci'},
    'qemu_vga': {'driver': 'virtio-vga'},
    'qemu_usb': {'driver': 'qemu-xhci', 'p2': '8', 'p3': '8'},
    'usb_keyboard': {'driver': 'usb-kbd', 'bus': 'qemu_usb.0'},
    'usb_tablet': {'driver': 'usb-tablet', 'bus': 'qemu_usb.0'},
    'qemu_spice_usb1': {'driver': 'usb-redir', 'chardev': 'qemu_spice-usb-chardev1'},
    'qemu_spice_usb2': {'driver': 'usb-redir', 'chardev': 'qemu_spice-usb-chardev2'},
    'qemu_spice_usb3': {'driver': 'usb-redir', 'chardev': 'qemu_spice-usb-chardev3'}
  }
}

def find_fdset(name):
  """
  Find the fdset corresponding to the given opaque name.
  :param name: The opaque name
  """
  for fdset in run_command('query-fdsets'):
    for fd in fdset['fds']:
      if fd.get('opaque', '').endswith(':' + name):
        return '/dev/fdset/{}'.format(int(fdset['fdset-id']))
  return None

def remap_storage(dev, drive):
  """
  Remap a storage device onto a SATA port
  :param dev: The dictionary representing the original device
  :param drive: The SATA drive
  """
  # Get data from the device
  qdev = dev['qdev']
  inserted = dev['inserted']
  fdset = 'fdset{}'.format(inserted['file'].split('/')[-1])
  node_name = inserted['node-name']
  driver = inserted['drv']

  log_info('[macOS scriptlet] Remapping disk {} to {}'.format(node_name, drive))

  if driver not in ['host_device', 'qcow2']:
    fail('[macOS scriptlet] unrecognized driver {}'.format(driver))

  blockdev = {'discard': 'unmap',
              'driver': inserted['drv'],
              'node-name': fdset}

  file = {'filename': inserted['file'], 'locking': 'off', 'read-only': inserted['ro']}

  if driver == 'host_device':
    # In the case of a non-QCOW2-backed device, simply pass it through
    blockdev['aio'] = 'native'
    blockdev['cache'] = {'direct': True, 'no-flush': False}
    blockdev.update(file)
  elif driver == 'qcow2':
    # In the case of a QCOW2-backed device, reconstruct the right parameters
    file['driver'] = 'file'
    file['aio'] = 'threads'
    file['cache'] = {'direct': False, 'no-flush': False}
    blockdev['file'] = file

    if find_fdset(node_name + '_backing0') != None:
      blockdev['backing'] = node_name + '_backing0'

    data_file = find_fdset(node_name + '_raw')
    if data_file != None:
      blockdev['data-file'] = {'driver': 'host_device',
                               'filename': data_file,
                               'aio': 'threads',
                               'cache': {'direct': False, 'no-flush': False}}

  # Add the remapped blockdev
  run_qmp({'execute': 'blockdev-add', 'arguments': blockdev})

  # Attach this blockdev to the SATA drive
  qom_set(path='/machine/peripheral/{}'.format(drive), property='drive', value=fdset)

  # Unplug the original device
  if qdev.endswith('/virtio-backend'):
    qdev = qdev[:-15]
  log_info('[macOS scriptlet] Unplugging {}'.format(qdev))
  device_del(id=qdev)


def hmp(command):
  """
  Run an HMP command
  :param command: The command to execute
  """
  return run_qmp({'execute': 'human-monitor-command',
                  'arguments': {'command-line': command}})['return'].strip().split('\r\n')


def remap_network(netdev, dev_name, net_id, fds):
  """
  Remap a network device onto a USB card
  :param netdev: The original netdev name
  :param dev_name: The original device name
  :param net_id: The USB card number
  :param fds: The TAP FDs
  """
  # Get data from the device
  mac = qom_get(path='/machine/peripheral/{}'.format(dev_name), property='mac')
  name = 'net{}'.format(net_id)

  log_warn('[macOS scriptlet] Remapping NIC {} [{}] to {}; consider setting `io.bus: usb`'
           .format(netdev, mac, name))

  # Add a netdev with the same FDs
  netdev_add(type='tap', id=name, fds=':'.join(fds))

  # Attach this netdev to a new USB card
  device_add(driver='usb-net', id=name, netdev=name, mac=mac, bus='qemu_usb.0')

  # Unplug the original device
  run_command('set_link', name=dev_name, up=False)
  log_info('[macOS scriptlet] Unplugging {}'.format(dev_name))
  device_del(id=dev_name)


def patch_config(devices):
  """
  Patch QEMU configuration
  :param devices: The expanded devices dictionary
  """
  log_info('[macOS scriptlet] Reconfiguring QEMU')

  # Initialize a dummy block device for hot-remapping purposes
  set_qemu_cmdline(get_qemu_cmdline() +
                   ['-blockdev', 'node-name=devzero,driver=raw,'+
                                 'file.driver=host_device,file.filename=/dev/zero'])

  # Get initial QEMU configuration
  initial_conf = get_qemu_conf()
  conf = []

  # Remove a few unusable devices and immediately patch 9p shares
  deleted = ['{} "{}"'.format(prefix, name)
             for (prefix, devices) in DELETED_DEVICES.items() for name in devices]
  patched = {'{} "{}"'.format(prefix, name):conf for (prefix, entries) in PATCHED_DEVICES.items()
                                                 for (name, conf) in entries.items()}
  for device in initial_conf:
    name = device['name']
    if name in deleted:
      continue
    if 'driver' in device['entries'] and device['entries']['driver'] == 'virtio-9p-pci':
      device['entries'].pop('addr')
      device['entries']['bus'] = 'pcie.0'
    if name in patched:
      for (key, value) in patched[name].items():
        if value == None:
          device['entries'].pop(key)
        else:
          device['entries'][key] = value
    conf.append(device)

  # Incus 7.6+ already provides SPICE audio. Only add it on older versions.
  has_spice_audio = any([device['name'].startswith('audiodev ') and
                        device['entries'].get('driver') == 'spice'
                        for device in initial_conf])

  # Add necessary devices
  added = {'{} "{}"'.format(prefix, name): value for (prefix, devices) in ADDED_DEVICES.items()
                                                 for (name, value) in devices.items()}
  if has_spice_audio:
    added.pop('audiodev "snd0"', None)
    added.pop('device "qemu_audio"', None)
  for (name, entries) in added.items():
    conf.append({'name': name, 'entries': entries})

  # Add placeholder SATA disks
  sata_count = 0
  for (name, device) in devices.items():
    if (device['type'] == 'disk' and not name.startswith('iso-')
                                 and device.get('path', '/') == '/'):
      conf.append({'name': 'device "sata{}"'.format(sata_count),
                   'comment': 'Automatically generated SATA disk',
                   'entries': {'driver': 'virtio-blk-pci', 'drive': 'devzero', 'share-rw': 'on'}})
      sata_count += 1

  # Set the new configuration
  set_qemu_conf(conf)


def remap_devices():
  """Remap QEMU devices"""
  log_info('[macOS scriptlet] Remapping devices')

  # Initialize device numbers
  sata_id = 0
  net_id = 0

  # For each block device
  for dev in run_command('query-block'):
    # If the device is a non-CD-ROM Incus disk
    if dev['inserted']['node-name'].startswith('incus_') and 'tray_open' not in dev:
      # Remap it
      remap_storage(dev, 'sata{}'.format(sata_id))
      sata_id += 1

  # Scan the network FDs
  fds = {}
  for line in hmp('info network'):
    if line.startswith(' \\ '):
      netdev = line.split(':')[0][3:]
      if netdev not in fds:
        fds[netdev] = []
      if 'fd=' in line:
        fds[netdev].append(line.split('fd=')[1])

  # For each device
  for dev in qom_list(path='/machine/peripheral'):
    # If the device is a VirtIO PCI network device
    if dev['type'] == 'child<virtio-net-pci>':
      dev_name = dev['name']
      # Get its backend netdev
      netdev = qom_get(path='/machine/peripheral/{}'.format(dev_name), property='netdev')
      # And remap it
      remap_network(netdev, dev_name, net_id, fds[netdev])
      net_id += 1


def qemu_hook(instance, stage):
  """Scriptlet entry point"""
  if 'image.os' not in instance.config or instance.config['image.os'].lower() != "macos":
    fail('[macOS scriptlet] image.os needs to be set to macOS')
  if stage == 'config':
    patch_config(instance.expanded_devices)
  elif stage == 'pre-start':
    remap_devices()
