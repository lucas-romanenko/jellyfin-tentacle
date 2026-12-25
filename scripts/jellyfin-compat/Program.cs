using System.Collections.Immutable;
// refcheck <plugin.dll> <jellyfin dir>: every type and member the plugin references in Jellyfin's own assemblies (Jellyfin*, MediaBrowser*, Emby*) must exist there with those parameter and return types. Members of generic instantiations are not checked.
using System.Reflection;
using System.Reflection.Metadata;
using System.Reflection.PortableExecutable;
var plugin = args[0]; var dir = args[1];
var paths = Directory.GetFiles(dir, "*.dll").ToList();
using var mlc = new MetadataLoadContext(new PathAssemblyResolver(paths.Append(plugin)), "System.Private.CoreLib");
string[] ours = { "Jellyfin", "MediaBrowser", "Emby" };
using var pe = new PEReader(File.OpenRead(plugin));
var md = pe.GetMetadataReader();
string AsmOf(TypeReferenceHandle h) {
  var tr = md.GetTypeReference(h);
  return tr.ResolutionScope.Kind switch {
    HandleKind.AssemblyReference => md.GetString(md.GetAssemblyReference((AssemblyReferenceHandle)tr.ResolutionScope).Name),
    HandleKind.TypeReference => AsmOf((TypeReferenceHandle)tr.ResolutionScope), _ => "" };
}
string FullName(TypeReferenceHandle h) {
  var tr = md.GetTypeReference(h);
  var n = (md.GetString(tr.Namespace) is var ns && ns.Length > 0 ? ns + "." : "") + md.GetString(tr.Name);
  return tr.ResolutionScope.Kind == HandleKind.TypeReference ? FullName((TypeReferenceHandle)tr.ResolutionScope) + "+" + md.GetString(tr.Name) : n;
}
Type? Resolve(TypeReferenceHandle h) {
  var a = AsmOf(h); var p = paths.FirstOrDefault(x => Path.GetFileNameWithoutExtension(x) == a);
  if (p == null) return null;
  return mlc.LoadFromAssemblyPath(p).GetType(FullName(h), false);
}
int missing = 0, checkedN = 0;
foreach (var h in md.TypeReferences) {
  var a = AsmOf(h); if (!ours.Any(o => a.StartsWith(o))) continue;
  checkedN++;
  if (Resolve(h) == null) { Console.WriteLine($"MISSING TYPE {a}: {FullName(h)}"); missing++; }
}
var prov = new SigProv(md);
foreach (var h in md.MemberReferences) {
  var mr = md.GetMemberReference(h);
  if (mr.Parent.Kind != HandleKind.TypeReference) continue; // generic instantiations skipped
  var th = (TypeReferenceHandle)mr.Parent; var a = AsmOf(th);
  if (!ours.Any(o => a.StartsWith(o))) continue;
  var t = Resolve(th); if (t == null) continue;
  var name = md.GetString(mr.Name); checkedN++;
  var all = BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance | BindingFlags.Static;
  bool ok;
  string want;
  if (mr.GetKind() == MemberReferenceKind.Field) { ok = t.GetField(name, all) != null; want = name; }
  else {
    var sig = mr.DecodeMethodSignature(prov, null);
    want = $"{name}({string.Join(", ", sig.ParameterTypes)})";
    IEnumerable<MethodBase> cands = name == ".ctor" ? t.GetConstructors(all) : AllMethods(t, all).Where(m => m.Name == name);
    ok = cands.Any(m => m.GetParameters().Length == sig.ParameterTypes.Length &&
      m.GetParameters().Select(p => Norm(p.ParameterType)).SequenceEqual(sig.ParameterTypes.Select(Norm2)) &&
      (m is not MethodInfo mi || Norm(mi.ReturnType) == sig.ReturnType));
  }
  if (!ok) { Console.WriteLine($"MISSING MEMBER {a}: {FullName(th)}::{want}"); missing++; }
}
Console.WriteLine($"checked {checkedN} references into Jellyfin assemblies, {missing} missing");
return missing == 0 ? 0 : 1;
static IEnumerable<MethodInfo> AllMethods(Type t, BindingFlags f) {
  var r = t.GetMethods(f).AsEnumerable();
  if (t.IsInterface) foreach (var i in t.GetInterfaces()) r = r.Concat(i.GetMethods(f));
  return r;
}
static string Norm(Type t) { var n = t.IsGenericParameter ? "!" : (t.IsGenericType && !t.IsGenericTypeDefinition ? t.GetGenericTypeDefinition().FullName! + "[" + string.Join(",", t.GetGenericArguments().Select(Norm)) + "]" : t.IsGenericType ? t.GetGenericTypeDefinition().FullName! : (t.IsArray ? Norm(t.GetElementType()!) + "[]" : t.IsByRef ? Norm(t.GetElementType()!) + "&" : t.FullName ?? t.Name)); return n; }
static string Norm2(string s) => s;
sealed class SigProv : ISignatureTypeProvider<string, object?> {
  readonly MetadataReader md; public SigProv(MetadataReader m) { md = m; }
  public string GetPrimitiveType(PrimitiveTypeCode c) => c switch {
    PrimitiveTypeCode.Boolean => "System.Boolean", PrimitiveTypeCode.Int32 => "System.Int32", PrimitiveTypeCode.Int64 => "System.Int64",
    PrimitiveTypeCode.String => "System.String", PrimitiveTypeCode.Object => "System.Object", PrimitiveTypeCode.Void => "System.Void",
    PrimitiveTypeCode.Double => "System.Double", PrimitiveTypeCode.Single => "System.Single", PrimitiveTypeCode.Byte => "System.Byte",
    PrimitiveTypeCode.Int16 => "System.Int16", PrimitiveTypeCode.UInt32 => "System.UInt32", PrimitiveTypeCode.UInt64 => "System.UInt64",
    PrimitiveTypeCode.Char => "System.Char", PrimitiveTypeCode.IntPtr => "System.IntPtr", PrimitiveTypeCode.UInt16 => "System.UInt16",
    PrimitiveTypeCode.SByte => "System.SByte", PrimitiveTypeCode.UIntPtr => "System.UIntPtr", _ => c.ToString() };
  public string GetTypeFromDefinition(MetadataReader r, TypeDefinitionHandle h, byte k) { var d = r.GetTypeDefinition(h); return r.GetString(d.Namespace) + "." + r.GetString(d.Name); }
  public string GetTypeFromReference(MetadataReader r, TypeReferenceHandle h, byte k) {
    var tr = r.GetTypeReference(h);
    if (tr.ResolutionScope.Kind == HandleKind.TypeReference) return GetTypeFromReference(r, (TypeReferenceHandle)tr.ResolutionScope, k) + "+" + r.GetString(tr.Name);
    var ns = r.GetString(tr.Namespace); return (ns.Length > 0 ? ns + "." : "") + r.GetString(tr.Name); }
  public string GetTypeFromSpecification(MetadataReader r, object? c, TypeSpecificationHandle h, byte k) => r.GetTypeSpecification(h).DecodeSignature(this, c);
  public string GetSZArrayType(string e) => e + "[]";
  public string GetArrayType(string e, ArrayShape s) => e + "[]";
  public string GetByReferenceType(string e) => e + "&";
  public string GetPointerType(string e) => e + "*";
  public string GetGenericInstantiation(string g, ImmutableArray<string> a) => g + "[" + string.Join(",", a) + "]";
  public string GetGenericMethodParameter(object? c, int i) => "!";
  public string GetGenericTypeParameter(object? c, int i) => "!";
  public string GetFunctionPointerType(MethodSignature<string> s) => "fnptr";
  public string GetModifiedType(string m, string u, bool req) => u;
  public string GetPinnedType(string e) => e;
}
