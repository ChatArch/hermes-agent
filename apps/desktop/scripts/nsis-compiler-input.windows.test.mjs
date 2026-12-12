import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { spawnSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { pathToFileURL } from 'node:url'
import { expect, test } from 'vitest'

test.skipIf(process.platform !== 'win32')('the actual NSIS target keeps inline directives intact through a custom batch compiler', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'nsis custom compiler '))
  try {
    const resources = path.join(root, 'resources')
    const compiler = path.join(resources, 'custom')
    fs.mkdirSync(compiler, { recursive: true })
    const receipt = path.join(root, 'compiler.json')
    const probe = path.join(compiler, 'compiler.cjs')
    fs.writeFileSync(probe, `let data = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', chunk => { data += chunk });
process.stdin.on('end', () => require('node:fs').writeFileSync(${JSON.stringify(receipt)}, JSON.stringify({args: process.argv.slice(2), script: data})));
`)
    fs.writeFileSync(path.join(compiler, 'makensis.cmd'), `@echo off\r\n"${process.execPath}" "${probe}" %*\r\n`)
    const require = createRequire(import.meta.url)
    const target = new URL('./targets/win/nsis/NsisTarget.js', pathToFileURL(require.resolve('app-builder-lib'))).href
    const launcher = path.join(root, 'compile.mjs')
    const script = 'Section\r\n  DetailPrint "hello $$world"\r\nSectionEnd\r\n'
    const outfile = path.join(root, 'Hermes & user installer.exe')
    const commands = { OutFile: `"${outfile}"`, VIAddVersionKey: ['ProductName "Hermes"', 'FileDescription "Agent & tools"'] }
    const context = { options: { warningsAsErrors: false }, packager: { debugLogger: { isEnabled: false },
      config: { toolsets: { nsis: { url: 'file://' + compiler } } }, buildResourcesDir: resources } }
    fs.writeFileSync(launcher, `import { NsisTarget } from ${JSON.stringify(target)};
await NsisTarget.prototype.executeMakensis.call(${JSON.stringify(context)},
{APP_ID:'com.example.hermes',BUILD_UNINSTALLER:null}, ${JSON.stringify(commands)}, ${JSON.stringify(script)}, {skipSizeVerification:true});
`)
    const result = spawnSync(process.execPath, ['--import', new URL('./patch-electron-builder-nsis.mjs', import.meta.url).href, launcher],
      { encoding: 'utf8', timeout: 20000 })
    expect(result.status, result.stderr).toBe(0)
    const readback = JSON.parse(fs.readFileSync(receipt, 'utf8'))
    expect(readback.args).toEqual(['-INPUTCHARSET', 'UTF8', '-DAPP_ID=com.example.hermes', '-DBUILD_UNINSTALLER', '-'])
    expect(readback.script).toBe(`OutFile "${outfile}"\nVIAddVersionKey ProductName "Hermes"\nVIAddVersionKey FileDescription "Agent & tools"\n${script}`)
    const changedDependency = path.join(root, 'changed-dependency.mjs')
    fs.writeFileSync(changedDependency, `import { registerHooks } from 'node:module';
registerHooks({load(url, context, nextLoad) {
  return url === ${JSON.stringify(target)} ? {format:'module',source:'export class NsisTarget {}',shortCircuit:true} : nextLoad(url, context);
}});
`)
    const refused = spawnSync(process.execPath, ['--import', pathToFileURL(changedDependency).href,
      '--import', new URL('./patch-electron-builder-nsis.mjs', import.meta.url).href, launcher], { encoding: 'utf8', timeout: 10000 })
    expect(refused.status).not.toBe(0)
    expect(refused.stderr).toContain('NSIS compiler invocation changed; revalidate')
  } finally {
    fs.rmSync(root, { recursive: true, force: true })
  }
})
