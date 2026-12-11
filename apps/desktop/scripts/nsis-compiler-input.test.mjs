import { expect, test } from 'vitest'
import { spawnSync } from 'node:child_process'
import { nsisCompilerInput } from './nsis-compiler-input.mjs'

test('inline directives retain order and exact quoting before the complete stdin script', () => {
  const script = '!include "MUI2.nsh"\r\nSection\r\n  DetailPrint "$$value"\r\nSectionEnd\r\n'
  const commands = [
    '-XOutFile "C:\\build & test\\Hermes installer.exe"',
    '-XVIAddVersionKey /LANG=1033 ProductName "Hermes $\\"Agent$\\""',
    '-XSetCompressor /SOLID lzma',
  ]
  const args = ['-WX', '-INPUTCHARSET', 'UTF8', '-DAPP_ID=com.example.hermes', ...commands, '-']
  const original = [...args]
  const result = nsisCompilerInput(args, script)
  expect(result.args).toEqual(['-WX', '-INPUTCHARSET', 'UTF8', '-DAPP_ID=com.example.hermes', '-'])
  expect(result.script).toBe(commands.map(argument => argument.slice(2)).join('\n') + '\n' + script)
  expect(args).toEqual(original)
})

test('defines retain their compiler encoding rather than being requoted as script strings', () => {
  const defines = ['-DQUOTES=hello $\\"world$\\"', '-DDOLLARS=$$x ${NSISDIR} $(name)',
    '-DPATH=C:\\tools\\', '-DNEWLINE=first$\\nsecond', '-DEMPTY=', '-DBOOLEAN']
  const script = 'Section\nSectionEnd\n'
  expect(nsisCompilerInput([...defines, '-XUnicode true', '-'], script)).toEqual({
    args: [...defines, '-'], script: 'Unicode true\n' + script,
  })
  expect(nsisCompilerInput([...defines, '-'], script)).toEqual({ args: [...defines, '-'], script })
})

test('a UTF-8 signature stays at the start rather than becoming a script token', () => {
  expect(nsisCompilerInput(['-XUnicode true', '-'], '\uFEFFSection\r\nSectionEnd\r\n')).toEqual({
    args: ['-'], script: '\uFEFFUnicode true\nSection\r\nSectionEnd\r\n',
  })
})

test('the legacy compiler preload leaves unrelated module execution unchanged', () => {
  const result = spawnSync(process.execPath, ['--import', new URL('./patch-electron-builder-nsis.mjs', import.meta.url).href,
    '--input-type=module', '-e', 'process.stdout.write("unrelated-module")'], { encoding: 'utf8', timeout: 10000 })
  expect(result.status, result.stderr).toBe(0)
  expect(result.stdout).toBe('unrelated-module')
})

test('moving directives never admits line breaks that batch argument safety refused', () => {
  for (const newline of ['\n', '\r', '\r\n']) {
    expect(() => nsisCompilerInput([`-XOutFile "safe.exe"${newline}!system payload`, '-'], 'Section\nSectionEnd\n'))
      .toThrow('NSIS inline directives cannot contain line breaks')
  }
})
