// Only the legacy Windows installer uses NSIS. Keep its compiler directives off
// the .cmd wrapper's command line without weakening cross-spawn's batch escaping.
import { createRequire, registerHooks } from 'node:module'
import { pathToFileURL } from 'node:url'

if (process.platform === 'win32') {
  const require = createRequire(import.meta.url)
  const builder = pathToFileURL(require.resolve('app-builder-lib'))
  const target = new URL('./targets/win/nsis/NsisTarget.js', builder).href
  const helper = new URL('./nsis-compiler-input.mjs', import.meta.url).href
  const needle = `        const makensis = await getMakeNsisPath(this.packager.config.toolsets?.nsis, this.packager.buildResourcesDir);
        const { stdout, stderr } = await spawnAndWriteWithOutput(makensis.path, args, script, {`
  const replacement = `        const makensis = await getMakeNsisPath(this.packager.config.toolsets?.nsis, this.packager.buildResourcesDir);
        const input = nsisCompilerInput(args, script);
        const { stdout, stderr } = await spawnAndWriteWithOutput(makensis.path, input.args, input.script, {`
  registerHooks({
    load(url, context, nextLoad) {
      const loaded = nextLoad(url, context)
      if (url !== target) return loaded
      const source = loaded.source.toString()
      if (source.split(needle).length !== 2) {
        throw new Error('NSIS compiler invocation changed; revalidate patch-electron-builder-nsis.mjs')
      }
      return { ...loaded, source: `import { nsisCompilerInput } from ${JSON.stringify(helper)};\n${source.replace(needle, replacement)}` }
    }
  })
}
